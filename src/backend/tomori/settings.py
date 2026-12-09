"""应用和 Compose 数据库的配置来源、校验及连接参数。"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import quote, unquote, urlsplit

import yaml
from pydantic import Field, field_validator, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

# ── 代码常量（单点事实源） ──
VISION_TIMEOUT_SECONDS: int = 60
MAX_IMAGE_PIXELS: int = 40_000_000
MAX_FILES_PER_REQUEST: int = 10
SLA_SCAN_INTERVAL_SECONDS: int = 60

_WEAK_CREDENTIAL_TOKENS: frozenset[str] = frozenset(
    {
        "changeme",
        "secret",
        "password",
        "dev",
        "test",
        "admin",
        "root",
        "postgres",
        "tomori",
        "123456",
        "12345678",
        "qwerty",
    }
)

# 已知本地开发/演示默认密钥与口令的 SHA-256 单向摘要（源码零明文口令字面量）
_KNOWN_DEV_DEFAULT_SHA256: frozenset[str] = frozenset(
    {
        "35bcda5613825e1ca2e1bace2f0225eba027de2e73bfd10af8fe7828e7f0d289",
        "325c36f7e73f867c48d809c38330446c1d01c268e57797ae18a1d4cc4c9a9fb3",
        "f6a573f0304bfc9cbf36966b90ef0a29109325da46d908f45f4502ce06b8224a",
        "dc263f54c7c5a1aabe6bafe59171c0afcf85f7b9f2f1b491cd84020ad5a75267",
        "309939fbe762c2051f281cee664648492ef0ee30619a4c55d3907040524159ed",
        "0626fec28dcf1ea24c433d39ad287087c39cf76d6c443d19e2de4ec3718e94ce",
        "540b902727b360e5e63979026db2a0caee9162d0fd08d615ccb2c5e63d00c0b6",
    }
)

_PRODUCTION_EXAMPLE_FORBIDDEN_FIELDS: frozenset[str] = frozenset(
    {
        "seed_demo",
        "jwt_secret_key",
        "tomori_pg_password",
        "database_url",
        "test_database_url",
        "e2e_database_url",
        "demo_admin_password",
        "demo_inspector_password",
        "demo_technician_password",
    }
)

_NULL_TO_EMPTY_STR_FIELDS: frozenset[str] = frozenset(
    {
        "tomori_pg_password",
        "database_url",
        "test_database_url",
        "e2e_database_url",
        "demo_admin_password",
        "demo_inspector_password",
        "demo_technician_password",
    }
)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _resolve_default_config_dir() -> Path | None:
    settings_file = Path(__file__).resolve()
    if len(settings_file.parents) > 3:
        repo_config = settings_file.parents[3] / "config"
        if repo_config.is_dir():
            return repo_config
    container_config = Path("/app/config")
    if container_config.is_dir():
        return container_config
    return None


def _read_yaml_mapping(yaml_path: Path) -> Mapping[str, Any]:
    if not yaml_path.is_file():
        return {}
    error_detail: str | None = None
    loaded: Any = None
    try:
        loaded = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        error_detail = f"Invalid UTF-8 encoding in YAML configuration file: {yaml_path}"
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
        if mark is not None and hasattr(mark, "line") and hasattr(mark, "column"):
            location = f"{yaml_path} (line {mark.line + 1}, column {mark.column + 1})"
        else:
            location = str(yaml_path)
        error_detail = f"Invalid YAML syntax in configuration file: {location}"
    if error_detail is not None:
        raise ValueError(error_detail)
    if loaded is None:
        return {}
    if not isinstance(loaded, Mapping):
        raise ValueError(f"YAML configuration file must contain a mapping: {yaml_path}")
    return loaded


def _configured_credential_values(data: Mapping[str, Any]) -> set[str]:
    values: set[str] = set()
    for key in _PRODUCTION_EXAMPLE_FORBIDDEN_FIELDS - {"seed_demo"}:
        raw = data.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        if key in {"database_url", "test_database_url", "e2e_database_url"}:
            try:
                raw = unquote(urlsplit(raw).password or "")
            except ValueError:
                raise ValueError("Invalid database URL in configuration") from None
        if raw.strip():
            values.add(raw.strip())
    return values


def _is_weak_or_default_jwt_secret(raw: str) -> bool:
    cleaned = raw.strip()
    return (
        len(cleaned) < 16
        or cleaned.lower() in _WEAK_CREDENTIAL_TOKENS
        or _sha256_hex(cleaned) in _KNOWN_DEV_DEFAULT_SHA256
    )


def _is_weak_or_default_db_password(raw: str) -> bool:
    cleaned = raw.strip()
    return (
        len(cleaned) < 8
        or cleaned.lower() in _WEAK_CREDENTIAL_TOKENS
        or _sha256_hex(cleaned) in _KNOWN_DEV_DEFAULT_SHA256
    )


def _build_postgres_dsn(
    *,
    user: str,
    password: str,
    host: str,
    port: int,
    db_name: str,
) -> str:
    encoded_user = quote(user, safe="")
    encoded_password = quote(password, safe="")
    encoded_database = quote(db_name, safe="")
    return f"postgresql+psycopg://{encoded_user}:{encoded_password}@{host}:{port}/{encoded_database}"


class YamlConfigSettingsSource(PydanticBaseSettingsSource):
    """基于 `yaml.safe_load` 的顶层 `config/*.yml` 配置源。"""

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        *,
        filename: str,
        explicit_config_dir: Any,
        has_explicit_config_dir: bool,
        env_file_disabled: bool,
        is_example: bool = False,
    ) -> None:
        super().__init__(settings_cls)
        self._filename = filename
        self._explicit_config_dir = explicit_config_dir
        self._has_explicit_config_dir = has_explicit_config_dir
        self._env_file_disabled = env_file_disabled
        self._is_example = is_example

    def _resolve_config_dir(self) -> Path | None:
        if self._has_explicit_config_dir:
            if self._explicit_config_dir is None:
                return None
            raw_explicit = str(self._explicit_config_dir).strip()
            return Path(raw_explicit) if raw_explicit else None

        # 隔离单元测试契约：Settings(_env_file=None, ...)
        # 且未显式指定 tomori_config_dir 时跳过 YAML
        if self._env_file_disabled:
            return None

        state_dir = self.current_state.get("tomori_config_dir")
        if state_dir is not None and str(state_dir).strip():
            return Path(str(state_dir).strip())

        env_dir = os.environ.get("TOMORI_CONFIG_DIR")
        if env_dir is not None and env_dir.strip():
            return Path(env_dir.strip())

        return _resolve_default_config_dir()

    def get_field_value(
        self, field: FieldInfo, field_name: str
    ) -> tuple[Any, str, bool]:
        data = self._load_filtered_data()
        return data.get(field_name), field_name, False

    def _load_filtered_data(self) -> dict[str, Any]:
        config_dir = self._resolve_config_dir()
        if config_dir is None:
            return {}
        raw_mapping = _read_yaml_mapping(config_dir / self._filename)
        if not raw_mapping:
            return {}

        mapped: dict[str, Any] = {}
        for raw_key, raw_val in raw_mapping.items():
            field_name = str(raw_key).strip().lower()
            if field_name not in self.settings_cls.model_fields:
                continue
            if raw_val is None and field_name in _NULL_TO_EMPTY_STR_FIELDS:
                mapped[field_name] = ""
            else:
                mapped[field_name] = raw_val

        if self._is_example:
            effective_env = self.current_state.get(
                "app_env", mapped.get("app_env", "development")
            )
            if str(effective_env or "").strip().lower() == "production":
                public_values = _configured_credential_values(mapped)
                supplied_values = _configured_credential_values(self.current_state)
                if public_values & supplied_values:
                    raise ValueError(
                        "Public example credentials must not be used in production"
                    )
                for secret_field in _PRODUCTION_EXAMPLE_FORBIDDEN_FIELDS:
                    mapped.pop(secret_field, None)

        return mapped

    def __call__(self) -> dict[str, Any]:
        return self._load_filtered_data()


class Settings(BaseSettings):
    """应用运行时配置。

    配置加载优先级（由高到低）：
    `init_settings > env_settings > src/backend/.env > config/application.local.yml
    > config/application.yml > file secrets > config/application.example.yml`。

    显式数据库 DSN 按原值保存。应用和 Alembic 在线迁移在创建异步引擎时，
    为未指定驱动的 `postgresql://` DSN 选用 psycopg。
    """

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    tomori_config_dir: Path | None = None
    tomori_compose_builtin_db: bool = False

    # ── Runtime ──
    app_env: Literal["development", "test", "e2e", "production"] = "development"
    # 演示种子开关（SEED_DEMO）：生产缺省关闭以避免启动时创建固定凭据账号
    seed_demo: bool = False
    seed_demo_profile: Literal["basic", "rich"] = "rich"
    tz: str = "Asia/Shanghai"

    # ── Non-production Demo Seed Passwords（源码零默认口令，
    # 由顶层 YAML 或环境变量注入） ──
    demo_admin_password: str = ""
    demo_inspector_password: str = ""
    demo_technician_password: str = ""

    @field_validator("tomori_config_dir", "demo_assets_dir", mode="before")
    @classmethod
    def _empty_path_str_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("app_env", "seed_demo_profile", mode="before")
    @classmethod
    def _normalize_choice(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    # ── PostgreSQL & psycopg v3（源码零默认口令） ──
    tomori_pg_host: str = "127.0.0.1"
    tomori_pg_port: int = 25432
    tomori_pg_user: str = "tomori"
    tomori_pg_password: str = ""
    tomori_pg_db: str = "tomori_dev"
    tomori_pg_test_db: str = "tomori_test"

    database_url: str = ""
    test_database_url: str = ""
    e2e_database_url: str = ""

    # ── Local Service Ports & CORS ──
    backend_host: str = "127.0.0.1"
    backend_port: int = 18141
    frontend_host: str = "127.0.0.1"
    frontend_port: int = 15173
    cors_origins: str = "http://127.0.0.1:15173,http://localhost:15173"

    # ── Auth / Security (jwt_secret_key 禁止设默认值) ──
    jwt_secret_key: str = Field(min_length=1)
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = Field(default=60, ge=1)
    login_rate_limit_attempts: int = Field(default=30, ge=1)
    login_rate_limit_window_seconds: int = Field(default=60, ge=1)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        raw_init_kwargs = getattr(init_settings, "init_kwargs", {})
        init_kwargs = raw_init_kwargs if isinstance(raw_init_kwargs, Mapping) else {}
        has_explicit_config_dir = "tomori_config_dir" in init_kwargs
        explicit_config_dir = init_kwargs.get("tomori_config_dir")
        env_file_disabled = (
            isinstance(dotenv_settings, DotEnvSettingsSource)
            and dotenv_settings.env_file is None
        )
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            YamlConfigSettingsSource(
                settings_cls,
                filename="application.local.yml",
                explicit_config_dir=explicit_config_dir,
                has_explicit_config_dir=has_explicit_config_dir,
                env_file_disabled=env_file_disabled,
            ),
            YamlConfigSettingsSource(
                settings_cls,
                filename="application.yml",
                explicit_config_dir=explicit_config_dir,
                has_explicit_config_dir=has_explicit_config_dir,
                env_file_disabled=env_file_disabled,
            ),
            file_secret_settings,
            YamlConfigSettingsSource(
                settings_cls,
                filename="application.example.yml",
                explicit_config_dir=explicit_config_dir,
                has_explicit_config_dir=has_explicit_config_dir,
                env_file_disabled=env_file_disabled,
                is_example=True,
            ),
        )

    @model_validator(mode="after")
    def _validate_jwt_secret(self) -> Self:
        if (
            self.app_env.strip().lower() == "production"
            and _is_weak_or_default_jwt_secret(self.jwt_secret_key)
        ):
            raise ValueError(
                "jwt_secret_key must not use development placeholder "
                "or weak default in production"
            )
        return self

    @model_validator(mode="after")
    def _validate_security_and_assemble_database_urls(self) -> Self:
        is_production = self.app_env.strip().lower() == "production"
        if is_production:
            if self.tomori_pg_password != "" and _is_weak_or_default_db_password(
                self.tomori_pg_password,
            ):
                raise ValueError(
                    "tomori_pg_password must not use development default "
                    "or weak password in production"
                )
            if not self.database_url.strip() and not self.tomori_pg_password.strip():
                raise ValueError(
                    "database_url or tomori_pg_password is required in production"
                )
            for field in ("database_url", "test_database_url", "e2e_database_url"):
                raw_url = getattr(self, field).strip()
                if not raw_url:
                    continue
                parsed = urlsplit(raw_url)
                if (
                    parsed.scheme not in {"postgresql", "postgresql+psycopg"}
                    or not parsed.hostname
                    or not parsed.username
                    or not parsed.path.strip("/")
                ):
                    raise ValueError(
                        f"{field} must be a valid PostgreSQL URL in production"
                    )
                url_pw = unquote(parsed.password) if parsed.password is not None else ""
                if _is_weak_or_default_db_password(url_pw):
                    raise ValueError(
                        f"{field} must not contain development default "
                        "or weak password in production"
                    )
            if not self.database_url.strip() and (
                not self.tomori_pg_host.strip()
                or not self.tomori_pg_user.strip()
                or not self.tomori_pg_db.strip()
            ):
                raise ValueError(
                    "PostgreSQL host, user and database are required in production"
                )

        if self.tomori_pg_password.strip():
            for field, db_name in (
                ("database_url", self.tomori_pg_db),
                ("test_database_url", self.tomori_pg_test_db),
                ("e2e_database_url", self.tomori_pg_test_db),
            ):
                if not getattr(self, field).strip():
                    dsn = _build_postgres_dsn(
                        user=self.tomori_pg_user,
                        password=self.tomori_pg_password,
                        host=self.tomori_pg_host,
                        port=self.tomori_pg_port,
                        db_name=db_name,
                    )
                    setattr(self, field, dsn)

        if self.tomori_compose_builtin_db:
            validate_compose_builtin_db(self)
        return self

    # ── Static Inspection & Repair Photo Storage ──
    upload_dir: Path = Path("./uploads")
    demo_assets_dir: Path | None = None
    max_upload_size_mb: int = Field(default=15, ge=1, le=15)
    allowed_image_extensions: str = "jpg,jpeg,png,webp"

    # ── Ultralytics YOLO26 Vision Inference ──
    yolo_weights_path: str = "./vision/weights/best.pt"
    yolo_device: str = "cpu"
    yolo_conf_threshold: float = Field(default=0.25, ge=0.0, le=1.0)
    yolo_iou_threshold: float = Field(default=0.45, ge=0.0, le=1.0)
    yolo_img_size: int = Field(default=1280, ge=64)
    yolo_inference_enabled: bool = True
    yolo_inference_mode: str = "auto"
    yolo_autoinstall: bool = False

    @property
    def max_upload_size_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def allowed_image_extension_set(self) -> set[str]:
        return {
            ext.strip().lower()
            for ext in self.allowed_image_extensions.split(",")
            if ext.strip()
        }


class PostgresSettings(Settings):
    """使用相同配置源与数据库守卫，供不需要 JWT 的 PostgreSQL 入口使用。"""

    jwt_secret_key: str = ""

    @model_validator(mode="after")
    def _validate_jwt_secret(self) -> Self:
        return self

    @model_validator(mode="after")
    def _require_postgres_credentials(self) -> Self:
        if not self.tomori_pg_password.strip():
            raise ValueError(
                "tomori_pg_password is required for the built-in PostgreSQL service"
            )
        return self


def validate_compose_builtin_db(settings: Settings) -> None:
    """确保内置数据库与所有连接串指向完全相同的实例和身份。"""
    if (
        settings.tomori_pg_host != "db"
        or settings.tomori_pg_port != 5432
        or not settings.tomori_pg_user.strip()
        or not settings.tomori_pg_password.strip()
        or not settings.tomori_pg_db.strip()
        or not settings.tomori_pg_test_db.strip()
    ):
        raise ValueError(
            "Built-in PostgreSQL configuration is incomplete or has invalid host/port"
        )

    for field in ("tomori_pg_user", "tomori_pg_db", "tomori_pg_test_db"):
        if len(getattr(settings, field).encode("utf-8")) > 63:
            raise ValueError(f"{field} must not exceed 63 UTF-8 bytes")

    if settings.tomori_pg_db == settings.tomori_pg_test_db:
        raise ValueError(
            "Built-in production and test database names must be different"
        )

    urls = (
        (settings.database_url, settings.tomori_pg_db),
        (settings.test_database_url, settings.tomori_pg_test_db),
        (settings.e2e_database_url, settings.tomori_pg_test_db),
    )
    for raw_url, expected_db in urls:
        try:
            parsed = urlsplit(raw_url)
            matches = (
                parsed.scheme == "postgresql+psycopg"
                and parsed.hostname == "db"
                and parsed.port == 5432
                and unquote(parsed.username or "") == settings.tomori_pg_user
                and unquote(parsed.password or "") == settings.tomori_pg_password
                and unquote(parsed.path.lstrip("/")) == expected_db
                and not parsed.query
                and not parsed.fragment
            )
        except ValueError:
            matches = False
        if not matches:
            raise ValueError(
                "Database URL does not match the built-in PostgreSQL configuration"
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """惰性加载并缓存配置；缺失 JWT_SECRET_KEY 时触发 ValidationError。"""
    return Settings()
