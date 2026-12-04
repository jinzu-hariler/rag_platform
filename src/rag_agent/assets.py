"""Immutable binary assets stored alongside the document ledger."""
from __future__ import annotations

import hashlib
import re

from .database import Database


class AssetStore:
    def __init__(self, database: Database) -> None:
        self.database = database
        binary_type = "BYTEA" if database.dialect == "postgresql" else "BLOB"
        with database.connect() as connection:
            connection.execute(f"""CREATE TABLE IF NOT EXISTS file_assets (
                sha256 TEXT PRIMARY KEY, content {binary_type} NOT NULL,
                size_bytes BIGINT NOT NULL, CHECK (size_bytes >= 0)
            )""")

    @staticmethod
    def digest(reference: str) -> str:
        digest = reference.removeprefix("db://assets/")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Invalid database asset reference")
        return digest

    def put(self, content: bytes) -> str:
        digest = hashlib.sha256(content).hexdigest()
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO file_assets (sha256, content, size_bytes) VALUES (?, ?, ?) "
                "ON CONFLICT (sha256) DO NOTHING", (digest, content, len(content)),
            )
        return f"db://assets/{digest}"

    def read(self, reference: str) -> bytes:
        digest = self.digest(reference)
        with self.database.connect() as connection:
            row = connection.execute("SELECT content FROM file_assets WHERE sha256 = ?", (digest,)).fetchone()
        if row is None:
            raise FileNotFoundError(f"Database asset not found: {digest}")
        content = bytes(row["content"])
        if hashlib.sha256(content).hexdigest() != digest:
            raise ValueError(f"Database asset checksum mismatch: {digest}")
        return content

    def info(self, reference: str) -> dict | None:
        """Read asset metadata without loading the binary into a file listing."""
        digest = self.digest(reference)
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT sha256, size_bytes FROM file_assets WHERE sha256 = ?", (digest,),
            ).fetchone()
        return dict(row) if row is not None else None

    def delete(self, reference: str) -> None:
        with self.database.connect() as connection:
            connection.execute("DELETE FROM file_assets WHERE sha256 = ?", (self.digest(reference),))
