"""Offline 10-trial writer-contention acceptance benchmark. Writes JSON to stdout."""
import json
import statistics
import sys
import tempfile
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE / "tests")]


def local_only(event, args):
    local = {"127.0.0.1", "::1", "localhost", None}
    if event == "socket.connect" and args[1][0] not in local:
        raise PermissionError("Offline benchmark")
    if event == "socket.getaddrinfo" and args[0] not in local:
        raise PermissionError("Offline benchmark")


sys.addaudithook(local_only)
from test_runtime_activity import desktop, measure_contention


if __name__ == "__main__":
    scratch = BASE / "tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as base, pytest.MonkeyPatch.context() as patch:
        with desktop(Path(base), patch) as (root, client):
            times = [measure_contention(root, client) for _ in range(10)]
    under_target = sum(t <= 300 for t in times)
    print(json.dumps(dict(writer_ms=1500, request_offset_ms=500, samples_ms=times,
                          median_ms=round(statistics.median(times), 2), p95_ms=max(times),
                          within_300_ms=under_target), indent=2))
    raise SystemExit(0 if under_target >= 9 else 1)
