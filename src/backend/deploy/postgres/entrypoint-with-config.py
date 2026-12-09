"""Resolve PostgreSQL configuration using the backend's settings implementation."""

import os
import sys

from tomori.settings import PostgresSettings, validate_compose_builtin_db


def main() -> None:
    try:
        settings = PostgresSettings()
        validate_compose_builtin_db(settings)
        if not all(
            (
                settings.tomori_pg_user,
                settings.tomori_pg_password,
                settings.tomori_pg_db,
                settings.tomori_pg_test_db,
            )
        ):
            raise ValueError("PostgreSQL configuration is incomplete")
    except Exception as exc:
        # Pydantic validation errors can include supplied secrets.
        print(
            f"PostgreSQL configuration invalid ({type(exc).__name__})", file=sys.stderr
        )
        raise SystemExit(1) from None

    if sys.argv[1:] == ["--healthcheck"]:
        os.execvp(
            "pg_isready",
            [
                "pg_isready",
                "-U",
                settings.tomori_pg_user,
                "-d",
                settings.tomori_pg_db,
                "-h",
                "127.0.0.1",
                "-p",
                str(settings.tomori_pg_port),
            ],
        )

    env = os.environ.copy()
    env.update(
        POSTGRES_USER=settings.tomori_pg_user,
        POSTGRES_PASSWORD=settings.tomori_pg_password,
        POSTGRES_DB=settings.tomori_pg_db,
        TOMORI_PG_DB=settings.tomori_pg_db,
        TOMORI_PG_TEST_DB=settings.tomori_pg_test_db,
    )
    os.execvpe("docker-entrypoint.sh", ["docker-entrypoint.sh", *sys.argv[1:]], env)


if __name__ == "__main__":
    main()
