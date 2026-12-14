"""Regression tests for library transactions and priority queue dispatch."""
import asyncio
import sqlite3

import pytest

from app.db import connect
from app.worker_lifecycle import poll_jobs


@pytest.mark.parametrize("mode", ["immediate", "deferred"])
def test_transaction_boundaries(tmp_path, mode):
    with connect(tmp_path) as db:
        assert not db.in_transaction
        db.execute("CREATE TABLE changes (value INTEGER)")
    with pytest.raises(RuntimeError, match="rollback"):
        with connect(tmp_path, transaction=mode) as db:
            assert db.in_transaction
            with connect(tmp_path) as other:
                other.execute("PRAGMA busy_timeout=0")
                if mode == "immediate":
                    with pytest.raises(sqlite3.OperationalError, match="locked"):
                        other.execute("BEGIN IMMEDIATE")
                else:
                    other.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO changes VALUES (1)")
            raise RuntimeError("rollback")
    with connect(tmp_path, transaction=mode) as db:
        assert not db.execute("SELECT * FROM changes").fetchall()
        db.execute("INSERT INTO changes VALUES (2)")
    with connect(tmp_path) as db:
        assert db.execute("SELECT value FROM changes").fetchone()[0] == 2


def test_dispatch_preserves_priority_and_cancellation():
    async def exercise():
        pending = [["abstract", "notes"], ["body"]]
        calls = []
        complete = asyncio.Event()

        async def run(job):
            calls.append(job)
            if len(calls) == 3:
                complete.set()

        def queue(items):
            return (lambda: items.pop(0) if items else None), run

        worker = asyncio.create_task(poll_jobs("test", list(map(queue, pending)), asyncio.Event()))
        try:
            await asyncio.wait_for(complete.wait(), timeout=5)
            assert calls == ["abstract", "notes", "body"]
        finally:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker

    asyncio.run(exercise())
