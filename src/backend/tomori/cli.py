"""统一数据库迁移与可选演示数据初始化 CLI（`tomori init-db` / `tomori seed-demo`）。"""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from alembic import command
from alembic.config import Config

from tomori.db import session as db_session_mod
from tomori.services.auth import seed_demo_data
from tomori.settings import Settings, get_settings

DemoSeedProfile = Literal["basic", "rich"]

logger = logging.getLogger(__name__)


def _resolve_alembic_ini(explicit_path: str | None = None) -> Path:
    if explicit_path is not None:
        candidate = Path(explicit_path).resolve()
        if not candidate.is_file():
            raise FileNotFoundError(f"Alembic config file not found: {candidate}")
        return candidate

    cwd_candidate = Path.cwd() / "alembic.ini"
    if cwd_candidate.is_file():
        return cwd_candidate.resolve()

    repo_candidate = Path(__file__).resolve().parents[1] / "alembic.ini"
    if repo_candidate.is_file():
        return repo_candidate

    raise FileNotFoundError(
        "Alembic config file 'alembic.ini' not found in current directory or backend directory"
    )


def run_upgrade_head(settings: Settings, *, alembic_ini: str | None = None) -> None:
    """使用当前 `settings.database_url` 执行 `alembic upgrade head`。"""
    ini_path = _resolve_alembic_ini(alembic_ini)
    alembic_cfg = Config(str(ini_path))
    script_loc = alembic_cfg.get_main_option("script_location")
    if script_loc and not Path(script_loc).is_absolute():
        resolved_loc = (ini_path.parent / script_loc).resolve()
        alembic_cfg.set_main_option("script_location", str(resolved_loc))
    alembic_cfg.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))
    command.upgrade(alembic_cfg, "head")


async def _seed_demo_once(*, profile: DemoSeedProfile | None = None) -> dict[str, int]:
    session_factory = db_session_mod.get_async_sessionmaker()
    try:
        async with session_factory() as session, session.begin():
            return await seed_demo_data(session, profile=profile)
    finally:
        await db_session_mod.get_engine().dispose()
        db_session_mod.get_engine.cache_clear()
        db_session_mod.get_async_sessionmaker.cache_clear()


def _is_production(settings: Settings) -> bool:
    return settings.app_env.strip().lower() == "production"


def _cmd_init_db(
    *,
    alembic_ini: str | None = None,
    profile: DemoSeedProfile | None = None,
) -> int:
    settings = get_settings()
    if settings.seed_demo and _is_production(settings):
        logger.error(
            "Refusing to seed demo accounts in production (APP_ENV=production, SEED_DEMO=true)"
        )
        return 1

    run_upgrade_head(settings, alembic_ini=alembic_ini)
    logger.info("Database schema upgraded to Alembic head")

    if not settings.seed_demo:
        logger.info("SEED_DEMO is false; skipping demo data seeding")
        return 0

    counts = asyncio.run(_seed_demo_once(profile=profile))
    logger.info("Demo data seeded successfully: %s", counts)
    return 0


def _cmd_seed_demo(*, profile: DemoSeedProfile | None = None) -> int:
    settings = get_settings()
    if _is_production(settings):
        logger.error("Refusing to run seed-demo in production (APP_ENV=production)")
        return 1

    counts = asyncio.run(_seed_demo_once(profile=profile))
    logger.info("Demo data seeded successfully: %s", counts)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tomori",
        description="Tomori database migration and demo initialization CLI",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    init_parser = subparsers.add_parser(
        "init-db",
        help="Run Alembic upgrade head and optionally seed demo data when SEED_DEMO=true",
    )
    init_parser.add_argument(
        "--alembic-ini",
        default=None,
        help="Optional explicit path to alembic.ini",
    )
    init_parser.add_argument(
        "--profile",
        choices=("basic", "rich"),
        default=None,
        help="Optional demo seed profile override (basic or rich; defaults to SEED_DEMO_PROFILE)",
    )

    seed_parser = subparsers.add_parser(
        "seed-demo",
        help="Idempotently seed demo accounts, assets, and scenarios",
    )
    seed_parser.add_argument(
        "--profile",
        choices=("basic", "rich"),
        default=None,
        help="Demo seed profile (basic or rich; defaults to SEED_DEMO_PROFILE)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.subcommand == "init-db":
            code = _cmd_init_db(alembic_ini=args.alembic_ini, profile=args.profile)
        elif args.subcommand == "seed-demo":
            code = _cmd_seed_demo(profile=args.profile)
        else:  # pragma: no cover - guarded by argparse required=True
            parser.error(f"Unknown subcommand: {args.subcommand}")
            return 2
    except Exception as exc:
        logger.error("Command '%s' failed (%s)", args.subcommand, type(exc).__name__)
        if argv is None:
            raise SystemExit(1) from None
        return 1

    if argv is None and code != 0:
        raise SystemExit(code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
