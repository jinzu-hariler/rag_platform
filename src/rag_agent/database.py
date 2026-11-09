from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any


class DatabaseConfigurationError(ValueError):
    pass


class DatabaseConnection:
    def __init__(self, connection: Any, dialect: str) -> None:
        self.connection = connection
        self.dialect = dialect

    def execute(self, sql: str, parameters: Any = ()) -> Any:
        if self.dialect == "postgresql":
            sql = sql.replace("?", "%s")
        return self.connection.execute(sql, parameters)

    def executescript(self, script: str) -> None:
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def __enter__(self) -> "DatabaseConnection":
        self.connection.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> Any:
        try:
            return self.connection.__exit__(exc_type, exc, traceback)
        finally:
            self.connection.close()


class Database:
    """Small DB-API adapter shared by SQLite and PostgreSQL."""

    def __init__(self, location: str | Path) -> None:
        value = str(location)
        if value.startswith(("postgresql://", "postgres://")):
            self.dialect = "postgresql"
            self.location: str | Path = value
            self.sqlite_path: Path | None = None
        elif "://" in value:
            raise DatabaseConfigurationError("database URL must use postgresql:// or postgres://")
        else:
            self.dialect = "sqlite"
            self.sqlite_path = Path(value).expanduser().resolve()
            self.location = self.sqlite_path
            self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> DatabaseConnection:
        if self.dialect == "sqlite":
            assert self.sqlite_path is not None
            connection = sqlite3.connect(self.sqlite_path, timeout=30)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA foreign_keys = ON")
            return DatabaseConnection(connection, self.dialect)

        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise DatabaseConfigurationError(
                "PostgreSQL support requires the project PostgreSQL dependency"
            ) from exc
        connection = psycopg.connect(
            str(self.location),
            connect_timeout=10,
            row_factory=dict_row,
        )
        return DatabaseConnection(connection, self.dialect)
