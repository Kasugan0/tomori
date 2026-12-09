"""Boundary tests for worker startup and database value conversion."""

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy.engine.default import DefaultDialect

from tomori.db.types import TZDateTime, ensure_utc, utc_now
from tomori.services.exceptions import AppError
from tomori.services.media_io.storage import (
    MediaPathTraversalError,
    resolve_evidence_paths,
    validate_upload_count,
)
from tomori.services.media_io.streams import reject_stream_fields


def test_tz_datetime_rejects_naive_and_normalizes_bind() -> None:
    column = TZDateTime()
    pg = DefaultDialect()
    assert column.process_bind_param(None, pg) is None
    aware = datetime(2026, 1, 1, 8, tzinfo=timezone(timedelta(hours=8)))
    assert column.process_bind_param(aware, pg) == datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(TypeError, match="timezone-aware"):
        column.process_bind_param(datetime(2026, 1, 1), pg)


def test_tz_datetime_validates_database_results() -> None:
    column = TZDateTime()
    pg = DefaultDialect()
    assert column.process_result_value(None, pg) is None
    assert column.process_result_value(datetime(2026, 1, 1), pg) == datetime(
        2026, 1, 1, tzinfo=UTC
    )
    aware = datetime(2026, 1, 1, tzinfo=UTC)
    assert column.process_result_value(aware, pg) == aware
    with pytest.raises(TypeError, match="Expected datetime"):
        column.process_result_value("2026-01-01", pg)


@pytest.mark.parametrize(
    ("storage_path", "reason"),
    [
        ("", "INVALID_STORAGE_PATH"),
        ("  ", "INVALID_STORAGE_PATH"),
        ("bad\x00path", "INVALID_STORAGE_PATH"),
        ("/etc/passwd", "PATH_TRAVERSAL_BLOCKED"),
        ("C:secret", "PATH_TRAVERSAL_BLOCKED"),
        ("a\\\\b", "PATH_TRAVERSAL_BLOCKED"),
        ("../secret", "PATH_TRAVERSAL_BLOCKED"),
    ],
)
def test_evidence_paths_reject_invalid_storage(
    tmp_path: Path, storage_path: str, reason: str
) -> None:
    with pytest.raises(MediaPathTraversalError) as caught:
        resolve_evidence_paths(storage_path, None, tmp_path)
    assert caught.value.code == "VALIDATION_ERROR"
    assert caught.value.details == {"reason": reason}


def test_evidence_paths_validate_analysis_and_symlink_boundaries(
    tmp_path: Path,
) -> None:
    base = tmp_path / "uploads"
    base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(MediaPathTraversalError) as caught:
        resolve_evidence_paths("escape/secret.jpg", None, base)
    assert caught.value.details == {"reason": "PATH_TRAVERSAL_BLOCKED"}
    for invalid in ("../escape", "a/b", "a\\\\b", "invalid id", "x\x00"):
        with pytest.raises(MediaPathTraversalError) as caught:
            resolve_evidence_paths("raw/image.jpg", invalid, base)
        assert caught.value.details == {"reason": "INVALID_ANALYSIS_ID"}
    raw, annotated = resolve_evidence_paths("raw/image.jpg", "test-123", base)
    assert raw == base / "raw/image.jpg"
    assert annotated == base / "vision/test-123_annotated.jpg"
    assert resolve_evidence_paths("raw/image.jpg", "  ", base) == (raw, None)
    (base / "vision").symlink_to(outside, target_is_directory=True)
    with pytest.raises(MediaPathTraversalError) as caught:
        resolve_evidence_paths("raw/image.jpg", "test-123", base)
    assert caught.value.details == {"reason": "PATH_TRAVERSAL_BLOCKED"}


def test_ensure_utc_rejects_naive_and_preserves_instant() -> None:
    assert ensure_utc().tzinfo == UTC
    assert utc_now().tzinfo == UTC
    with pytest.raises(ValueError, match="timezone-aware"):
        ensure_utc(datetime(2026, 1, 1))
    assert ensure_utc(
        datetime(2026, 1, 1, 8, tzinfo=timezone(timedelta(hours=8)))
    ) == datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("count", "minimum", "maximum", "expected"),
    [
        (-1, 1, 10, "VALIDATION_ERROR"),
        (0, 1, 10, "NO_FILES"),
        (1, 2, 10, "VALIDATION_ERROR"),
        (11, 1, 10, "TOO_MANY_FILES"),
    ],
)
def test_upload_count_invalid_boundaries(
    count: int, minimum: int, maximum: int, expected: str
) -> None:
    with pytest.raises(AppError) as caught:
        validate_upload_count(count, min_count=minimum, max_count=maximum)
    assert caught.value.code == expected
    assert caught.value.details == {
        "count": count,
        "min_count": minimum,
        "max_count": maximum,
    }


def test_upload_count_valid_boundaries() -> None:
    for count in (1, 10):
        validate_upload_count(count)
    validate_upload_count(0, min_count=0)


@pytest.mark.parametrize(
    "payload",
    [
        {"nested": {"camera_url": "anything"}},
        [("description", "rtsp://example.test/live")],
        {"note": [None, 1, "https://example.test/stream.m3u8"]},
    ],
)
def test_nested_stream_fields_are_rejected(payload: object) -> None:
    with pytest.raises(AppError) as caught:
        reject_stream_fields(payload)  # type: ignore[arg-type]
    assert caught.value.code == "MEDIA_VIDEO_STREAM_FORBIDDEN"
    assert caught.value.http_status == 415


def test_stream_inspection_accepts_static_media() -> None:
    reject_stream_fields({"caption": ["night scene", b"binary", None]})
    with pytest.raises(AppError) as caught:
        reject_stream_fields(field_names=["camera_url"])
    assert caught.value.details == {
        "detected_kind": "STREAM_FIELD",
        "field": "camera_url",
    }


def test_worker_lazy_exports_and_unknown_name() -> None:
    import tomori.workers as workers
    from tomori.workers import notifier, sla_scanner

    assert workers.compute_backoff_seconds is notifier.compute_backoff_seconds
    assert workers.run_sla_scan_once is sla_scanner.run_sla_scan_once
    with pytest.raises(AttributeError, match="not_a_worker"):
        workers.__getattr__("not_a_worker")


def test_cli_reports_command_failure_without_swallowing_exit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from tomori import cli

    def broken(**_kwargs: object) -> int:
        raise RuntimeError("migration failed")

    monkeypatch.setattr(cli, "_cmd_init_db", broken)
    assert cli.main(["init-db"]) == 1
    assert "RuntimeError" in caplog.text
    assert "migration failed" not in caplog.text
    monkeypatch.setattr("sys.argv", ["tomori", "init-db"])
    with pytest.raises(SystemExit) as caught:
        cli.main()
    assert caught.value.code == 1
    assert "migration failed" not in caplog.text


def test_notification_dispatcher_supports_only_configured_channel() -> None:
    from tomori.models.notification_task import NotificationTask
    from tomori.workers.notifier import default_channel_dispatcher

    default_channel_dispatcher(NotificationTask(channel="IN_APP"))
    for channel in ("SMS", "EMAIL"):
        with pytest.raises(
            RuntimeError, match=f"channel_{channel.lower()}_not_configured_in_v1"
        ):
            default_channel_dispatcher(NotificationTask(channel=channel))


async def test_notifier_loop_rejects_invalid_interval_and_stops() -> None:
    import asyncio

    from tomori.workers.notifier import notifier_loop

    stopped = asyncio.Event()
    stopped.set()
    with pytest.raises(ValueError, match="interval_seconds must be > 0"):
        await notifier_loop(stopped, interval_seconds=0)
    await notifier_loop(stopped)


async def test_sla_scanner_rejects_invalid_interval_and_stops() -> None:
    import asyncio

    from tomori.workers.sla_scanner import sla_scanner_loop

    stopped = asyncio.Event()
    stopped.set()
    with pytest.raises(ValueError, match="interval_seconds must be > 0"):
        await sla_scanner_loop(stopped, interval_seconds=0)
    await sla_scanner_loop(stopped)


def test_cli_alembic_path_resolution_and_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tomori.cli import _resolve_alembic_ini

    ini = tmp_path / "alembic.ini"
    ini.write_text("[alembic]\n", encoding="utf-8")
    assert _resolve_alembic_ini(str(ini)) == ini
    monkeypatch.chdir(tmp_path)
    assert _resolve_alembic_ini() == ini
    with pytest.raises(FileNotFoundError, match="Alembic config file not found"):
        _resolve_alembic_ini(str(tmp_path / "missing.ini"))


def test_cli_production_seed_guard_blocks_migration_and_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from tomori import cli

    migrate = Mock()
    seed = AsyncMock()
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: SimpleNamespace(app_env="production", seed_demo=True),
    )
    monkeypatch.setattr(cli, "run_upgrade_head", migrate)
    monkeypatch.setattr(cli, "_seed_demo_once", seed)
    assert cli.main(["init-db"]) == 1
    migrate.assert_not_called()
    seed.assert_not_called()


def test_cli_seed_disabled_migrates_without_seeding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from tomori import cli

    settings = SimpleNamespace(app_env="production", seed_demo=False)
    migrate = Mock()
    seed = AsyncMock()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "run_upgrade_head", migrate)
    monkeypatch.setattr(cli, "_seed_demo_once", seed)
    assert cli.main(["init-db", "--profile", "rich"]) == 0
    migrate.assert_called_once_with(settings, alembic_ini=None)
    seed.assert_not_called()


@pytest.mark.parametrize(
    "options", [["init-db", "--profile", "base"], ["seed-demo", "--profile", "base"]]
)
def test_cli_parser_rejects_unsupported_seed_arguments(
    options: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from unittest.mock import Mock

    from tomori import cli

    init_db = Mock()
    seed_demo = Mock()
    monkeypatch.setattr(cli, "_cmd_init_db", init_db)
    monkeypatch.setattr(cli, "_cmd_seed_demo", seed_demo)
    with pytest.raises(SystemExit) as caught:
        cli.main(options)
    assert caught.value.code == 2
    assert f"invalid choice: '{options[-1]}'" in capsys.readouterr().err
    init_db.assert_not_called()
    seed_demo.assert_not_called()


def test_cli_migrates_before_seeding_with_explicit_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock, call

    from tomori import cli

    settings = SimpleNamespace(app_env="development", seed_demo=True)
    actions = Mock()
    actions.migrate = Mock()
    actions.seed = AsyncMock(return_value={"accounts": 5})
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "run_upgrade_head", actions.migrate)
    monkeypatch.setattr(cli, "_seed_demo_once", actions.seed)

    assert (
        cli.main(["init-db", "--profile", "basic", "--alembic-ini", "custom.ini"]) == 0
    )
    assert actions.mock_calls == [
        call.migrate(settings, alembic_ini="custom.ini"),
        call.seed(profile="basic"),
    ]
    actions.seed.assert_awaited_once_with(profile="basic")


@pytest.mark.parametrize("seed_demo", [False, True])
@pytest.mark.parametrize(
    ("options", "profile"),
    [(["seed-demo"], None), (["seed-demo", "--profile", "rich"], "rich")],
)
def test_cli_seed_demo_seeds_without_migration_or_seed_flag(
    options: list[str],
    profile: str | None,
    seed_demo: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from tomori import cli

    settings = SimpleNamespace(app_env="development", seed_demo=seed_demo)
    migrate = Mock()
    seed = AsyncMock(return_value={"accounts": 5})
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "run_upgrade_head", migrate)
    monkeypatch.setattr(cli, "_seed_demo_once", seed)
    assert cli.main(options) == 0
    migrate.assert_not_called()
    seed.assert_awaited_once_with(profile=profile)


@pytest.mark.parametrize("seed_demo", [False, True])
def test_cli_seed_demo_rejects_production_without_migration(
    monkeypatch: pytest.MonkeyPatch, seed_demo: bool
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from tomori import cli

    settings = SimpleNamespace(app_env="production", seed_demo=seed_demo)
    migrate = Mock()
    seed = AsyncMock()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "run_upgrade_head", migrate)
    monkeypatch.setattr(cli, "_seed_demo_once", seed)
    assert cli.main(["seed-demo"]) == 1
    migrate.assert_not_called()
    seed.assert_not_called()


@pytest.mark.parametrize("image_format", ["PNG", "JPEG", "WEBP"])
def test_media_header_dimensions_for_real_encoded_images(image_format: str) -> None:
    import io

    from PIL import Image

    from tomori.services.media_io.images import _extract_header_dimensions

    output = io.BytesIO()
    Image.new("RGB", (37, 29), (15, 30, 45)).save(output, format=image_format)
    assert _extract_header_dimensions(output.getvalue(), image_format) == (37, 29)
    assert _extract_header_dimensions(output.getvalue()[:12], image_format) == (0, 0)


def test_save_upload_rejects_bad_buffers_and_preserves_success_content(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from tomori.services.media_io.images import ValidatedMediaFile
    from tomori.services.media_io.storage import cleanup_files, save_upload_file

    image = ValidatedMediaFile(
        content=b"image",
        ext="PNG",
        mime="image/png",
        width=2,
        height=2,
        sha256="a" * 64,
        size_bytes=5,
    )
    for invalid, code in (
        (replace(image, content=b""), "VALIDATION_ERROR"),
        (replace(image, ext="exe"), "UNSUPPORTED_IMAGE_FORMAT"),
    ):
        with pytest.raises(AppError) as caught:
            save_upload_file(invalid, tmp_path)
        assert caught.value.code == code
        assert list(tmp_path.iterdir()) == []
    relative, path = save_upload_file(
        image, tmp_path, now=datetime(2026, 1, 31, 20, tzinfo=UTC)
    )
    assert relative.startswith("2026/02/") and relative.endswith(".png")
    assert path.read_bytes() == b"image"
    cleanup_files([path, path, tmp_path])
    assert not path.exists()
    assert tmp_path.is_dir()


@pytest.mark.parametrize("width,height", [(0, 1), (1, 0), (-1, 5)])
def test_invalid_image_dimensions_rejected(width: int, height: int) -> None:
    from tomori.services.media_io.images import _check_dimensions

    with pytest.raises(AppError) as caught:
        _check_dimensions(width, height, max_pixels=100, file_index=2)
    assert caught.value.code == "UNSUPPORTED_IMAGE_FORMAT"
    assert caught.value.details == {"file_index": 2, "width": width, "height": height}


@pytest.mark.parametrize(
    "width,height,max_pixels", [(11, 10, 100), (12001, 1, 12001), (1, 12001, 12001)]
)
def test_oversize_dimensions_rejected(width: int, height: int, max_pixels: int) -> None:
    from tomori.services.media_io.images import _check_dimensions

    with pytest.raises(AppError) as caught:
        _check_dimensions(width, height, max_pixels=max_pixels, file_index=1)
    assert caught.value.code == "IMAGE_PIXEL_LIMIT_EXCEEDED"
    assert caught.value.details == {
        "file_index": 1,
        "width": width,
        "height": height,
        "pixels": width * height,
        "max_pixels": max_pixels,
    }


def test_image_dimensions_allow_exact_limit() -> None:
    from tomori.services.media_io.images import _check_dimensions

    _check_dimensions(10, 10, max_pixels=100, file_index=0)


@pytest.mark.parametrize(
    ("raw", "filename", "mime", "expected"),
    [
        (b"", "a.jpg", "image/jpeg", "VALIDATION_ERROR"),
        (b"123456", "a.jpg", "image/jpeg", "IMAGE_SIZE_EXCEEDED"),
        (b"x", "rtsp://example.test/live", None, "MEDIA_VIDEO_STREAM_FORBIDDEN"),
        (b"x", "a.mp4", None, "MEDIA_VIDEO_STREAM_FORBIDDEN"),
        (b"x", "a.png", "video/mp4", "MEDIA_VIDEO_STREAM_FORBIDDEN"),
        (b"x", "a.svg", "image/svg+xml", "UNSUPPORTED_IMAGE_FORMAT"),
        (b"x", "a.png", "application/pdf", "UNSUPPORTED_IMAGE_FORMAT"),
        (b"x", "a.png", "image/png", "UNSUPPORTED_IMAGE_FORMAT"),
    ],
)
def test_validate_media_rejection_priority(
    raw: bytes, filename: str, mime: str | None, expected: str
) -> None:
    from tomori.services.media_io.images import validate_and_normalize_image

    with pytest.raises(AppError) as caught:
        validate_and_normalize_image(
            raw, filename=filename, content_type=mime, max_bytes=5
        )
    assert caught.value.code == expected


def test_validate_media_normalizes_real_png_and_sha() -> None:
    import hashlib
    import io

    from PIL import Image

    from tomori.services.media_io.images import validate_and_normalize_image

    output = io.BytesIO()
    Image.new("RGB", (8, 7), "blue").save(output, format="PNG")
    result = validate_and_normalize_image(
        output.getvalue(), filename="image.png", content_type="image/png"
    )
    assert (result.width, result.height, result.ext, result.mime) == (
        8,
        7,
        "png",
        "image/png",
    )
    assert result.size_bytes == len(result.content)
    assert result.sha256 == hashlib.sha256(result.content).hexdigest()
