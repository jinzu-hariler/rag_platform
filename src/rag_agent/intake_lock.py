"""Short database lease around document identity decisions across processes."""
from contextlib import contextmanager
import time
import uuid


@contextmanager
def intake_lock(database):
    owner = uuid.uuid4().hex
    deadline = time.monotonic() + 30
    with database.connect() as connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS intake_locks (
            lock_key TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL
        )""")
    while True:
        now = time.time()
        with database.connect() as connection:
            cursor = connection.execute("""INSERT INTO intake_locks(lock_key, owner, expires_at)
                VALUES ('document_identity', ?, ?)
                ON CONFLICT(lock_key) DO UPDATE SET owner=excluded.owner, expires_at=excluded.expires_at
                WHERE intake_locks.expires_at < ?""", (owner, now + 120, now))
            acquired = cursor.rowcount == 1
        if acquired:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError("文档身份正在由另一任务处理，请稍后重试")
        time.sleep(.05)
    try:
        yield
    finally:
        with database.connect() as connection:
            connection.execute("DELETE FROM intake_locks WHERE lock_key='document_identity' AND owner=?", (owner,))
