"""Durable intake progress and results; no process-global result cache."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone

from rag_agent.database import Database


class ProcessingRuns:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.lock = threading.RLock()
        with database.connect() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS processing_runs (job_id TEXT PRIMARY KEY, state_json TEXT NOT NULL)")
            rows = connection.execute("SELECT job_id, state_json FROM processing_runs").fetchall()
            for row in rows:
                state = json.loads(row["state_json"])
                if state.get("status") in {"queued", "running"}:
                    state.update(status="failed", error="服务重启中断了处理，请重新提交；原件已保存在数据库")
                    connection.execute("UPDATE processing_runs SET state_json = ? WHERE job_id = ?",
                                       (json.dumps(state, ensure_ascii=False), row["job_id"]))

    def create(self, job_id: str, **values) -> dict:
        state = {"job_id": job_id, "status": "queued", "result": None, "error": None,
                 "created_at": datetime.now(timezone.utc).isoformat(), **values}
        with self.database.connect() as connection:
            connection.execute("INSERT INTO processing_runs (job_id, state_json) VALUES (?, ?)",
                               (job_id, json.dumps(state, ensure_ascii=False)))
        return state

    def get(self, job_id: str) -> dict | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT state_json FROM processing_runs WHERE job_id = ?", (job_id,)).fetchone()
        return json.loads(row["state_json"]) if row else None

    def list(self, limit: int = 30) -> list[dict]:
        with self.database.connect() as connection:
            rows = connection.execute("SELECT state_json FROM processing_runs").fetchall()
        return sorted((json.loads(row["state_json"]) for row in rows),
                      key=lambda item: (item.get("created_at", ""), item["job_id"]), reverse=True)[:limit]

    def update(self, job_id: str, **values) -> None:
        with self.lock:
            state = self.get(job_id)
            if state is None:
                raise KeyError(job_id)
            state.update(values)
            with self.database.connect() as connection:
                connection.execute("UPDATE processing_runs SET state_json = ? WHERE job_id = ?",
                                   (json.dumps(state, ensure_ascii=False), job_id))
