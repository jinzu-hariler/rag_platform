from __future__ import annotations

import pytest

from rag_agent.database import Database, DatabaseConfigurationError
from rag_agent.migration import MigrationError, migrate_sqlite


def test_database_detects_sqlite_and_postgresql_locations(tmp_path) -> None:
    sqlite_database = Database(tmp_path / "catalog.sqlite3")
    postgres_database = Database("postgresql://postgres:secret@localhost/postgres")

    assert sqlite_database.dialect == "sqlite"
    assert sqlite_database.sqlite_path == (tmp_path / "catalog.sqlite3").resolve()
    assert postgres_database.dialect == "postgresql"
    assert postgres_database.sqlite_path is None


def test_database_rejects_unknown_url_scheme() -> None:
    with pytest.raises(DatabaseConfigurationError):
        Database("mysql://localhost/catalog")


def test_sqlite_migration_requires_postgresql_target(tmp_path) -> None:
    source = tmp_path / "source.sqlite3"
    source.touch()
    target = Database(tmp_path / "target.sqlite3")

    with pytest.raises(MigrationError, match="must be PostgreSQL"):
        migrate_sqlite(source, target, tmp_path / "knowledge")
