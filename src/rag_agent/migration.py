from __future__ import annotations

from pathlib import Path
from typing import Any

from .catalog import LocalDocumentCatalog
from .database import Database


TABLES = (
    "documents",
    "document_versions",
    "claims",
    "claim_extractions",
    "claim_relations",
    "review_tasks",
)


class MigrationError(RuntimeError):
    pass


def migrate_sqlite(source_path: str | Path, target: Database, root: str | Path) -> dict[str, int]:
    source_path = Path(source_path).expanduser().resolve()
    if not source_path.is_file():
        raise FileNotFoundError(source_path)
    if target.dialect != "postgresql":
        raise MigrationError("SQLite migration target must be PostgreSQL")

    target_catalog = LocalDocumentCatalog(root, target.location)

    with target_catalog._connect() as target_connection:
        target_counts = {
            table: target_connection.execute(f"SELECT COUNT(*) AS count FROM {table}").fetchone()["count"]
            for table in TABLES
        }
    if any(target_counts.values()):
        occupied = ", ".join(f"{table}={count}" for table, count in target_counts.items() if count)
        raise MigrationError(
            f"target database is not empty ({occupied}); migration stopped without changing data"
        )

    source = Database(source_path)
    migrated: dict[str, int] = {}
    with source.connect() as source_connection, target_catalog._connect() as target_connection:
        source_tables = {
            row["name"] for row in source_connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        for table in TABLES:
            if table not in source_tables:
                migrated[table] = 0
                continue
            cursor = source_connection.execute(f"SELECT * FROM {table}")
            columns = [description[0] for description in cursor.description]
            if not columns:
                migrated[table] = 0
                continue
            names = ", ".join(columns)
            placeholders = ", ".join("?" for _ in columns)
            insert = (
                f"INSERT INTO {table} ({names}) VALUES ({placeholders}) "
                "ON CONFLICT DO NOTHING"
            )
            count = 0
            for row in cursor.fetchall():
                result = target_connection.execute(insert, tuple(row))
                count += max(0, result.rowcount)
            migrated[table] = count

    with target_catalog._connect() as target_connection:
        target_counts = {
            table: target_connection.execute(f"SELECT COUNT(*) AS count FROM {table}").fetchone()["count"]
            for table in TABLES
        }
    if any(migrated[table] != target_counts[table] for table in TABLES):
        raise MigrationError(
            f"post-migration row counts do not match: copied={migrated}, target={target_counts}"
        )
    return migrated
