"""Library-scoped write and shutdown barriers. Never replay a model request here."""

import asyncio
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager

LOG = logging.getLogger("workbench")


@contextmanager
def instance_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / "instance.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise RuntimeError("The data directory is already opened by another instance.") from None
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RuntimeError("The data directory is already opened by another instance.") from None
        yield


class FileWorker:
    """Single consumer for a persistent queue of local file jobs."""

    def __init__(self, root, name, interval, error_event):
        self.root = root
        self.interval = interval
        self.error_event = error_event
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self.loop, name=name, daemon=True)

    def start(self):
        self.recover()
        self.thread.start()

    def request_stop(self):
        self.stop.set()
        self.wake.set()

    def close(self):
        self.request_stop()
        self.thread.join()

    def loop(self):
        while not self.stop.is_set():
            try:
                if job := self.claim():
                    self.handle(job)
                    continue
            except Exception:
                LOG.error("event=%s", self.error_event)
            self.wake.wait(self.interval)
            self.wake.clear()


async def stop_dispatcher(task):
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def cancel_and_drain(*tasks):
    pending = [t for t in tasks if t is not None]
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def local_operation(function, *args):
    """Let a local write finish before closing or switching the library."""
    running = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        await asyncio.gather(running, return_exceptions=True)
        raise


async def claim_local(claim, *args):
    """Only retry local claims that failed due to SQLite contention."""
    while True:
        try:
            return await local_operation(claim, *args)
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", 0) & 255 not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            LOG.warning("event=worker_busy claim=%s", claim.__qualname__)
            await asyncio.sleep(.5)


async def poll_jobs(name, queues, wake=None):
    """Check queues in priority order. A failed handler is never replayed here."""
    while True:
        try:
            for claim, run in queues:
                if job := await claim_local(claim):
                    await run(job)
                    break
            else:
                await wait_for_work(wake)
        except Exception:
            LOG.error("event=%s_worker_error", name)
            await wait_for_work(wake)


async def wait_for_work(wake):
    if wake is None:
        return await asyncio.sleep(.25)
    try:
        await asyncio.wait_for(wake.wait(), timeout=.25)
    except TimeoutError:
        pass
    wake.clear()


async def stop_workers(analysis, importer, exporter, tex, agents, audit, verifier, reviewer):
    """Stop dispatch first. Keep shared HTTP clients alive until consumers drain."""
    dispatchers = [task for task in (analysis, verifier.task, reviewer.task) if task is not None]
    for task in dispatchers:
        task.cancel()
    workers = [w for w in (importer, exporter) if w.thread.ident is not None]
    for worker in workers:
        worker.request_stop()

    async def drain():
        pending = [tex.close(), agents.close(), audit.close(), *(asyncio.to_thread(w.close) for w in workers)]
        pending.extend(dispatchers)
        outcomes = await asyncio.gather(*pending, return_exceptions=True)
        outcomes.extend(await asyncio.gather(verifier.close(), reviewer.close(), return_exceptions=True))
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                LOG.error("event=worker_shutdown_failed error=%s", type(outcome).__name__)
                raise outcome

    await local_shutdown(drain())


async def local_shutdown(coro):
    task = asyncio.create_task(coro)
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=5)
    except TimeoutError:
        LOG.warning("event=worker_shutdown_slow elapsed_ms=5000")
        await asyncio.shield(task)
    finally:
        if not task.done():
            await asyncio.gather(task, return_exceptions=True)
