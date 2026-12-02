import subprocess
import sys
from pathlib import Path


def test_init_db_reports_seed_failure_after_alembic_logging_setup() -> None:
    repo = Path(__file__).resolve().parents[2]
    script = """
import io
import sys
from alembic import command
from alembic.config import Config
from tomori import cli

def fail_after_upgrade(**_kwargs):
    config = Config(sys.argv[1], output_buffer=io.StringIO())
    config.set_main_option("script_location", sys.argv[2])
    fake_password = "not-a-real-secret"
    url = "postgresql+psycopg://testuser:" + fake_password + "@localhost/test_db"
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head", sql=True)
    raise RuntimeError("演示授权已撤销: " + url)

cli._cmd_init_db = fail_after_upgrade
sys.exit(cli.main(["init-db"]))
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(repo / "src/backend/alembic.ini"),
            str(repo / "src/backend/migrations"),
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "RuntimeError" in result.stderr
    assert "postgresql+psycopg://" not in result.stderr
    assert "not-a-real-secret" not in result.stderr
    assert "postgresql+psycopg://" not in result.stdout
    assert "not-a-real-secret" not in result.stdout
