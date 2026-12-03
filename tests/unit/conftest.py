"""Unit-test environment bootstrap (pins test env without registering DB fixtures)."""

from __future__ import annotations

from integration.conftest import _configure_test_env, resolve_test_database_url

# Pin test env during unit-test import/collection so module-level `tomori.main` imports
# never touch `tomori_dev` or fail on missing `.env` JWT_SECRET_KEY.
_restore_test_env = _configure_test_env(resolve_test_database_url())


def pytest_unconfigure() -> None:
    _restore_test_env()
