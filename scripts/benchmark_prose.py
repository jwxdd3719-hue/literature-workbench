"""Offline, same page and model settings, no outbound calls."""
from pathlib import Path
import statistics
import sys
import time

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root), str(root/"tests")]
from test_visual import article, fitz, Caps, decide, db

with fitz.open() as doc:
    article(doc.new_page(width=600, height=800))
    data = doc.tobytes()
profile = dict(model="m", base="test", spec=Caps(pdf=2, context=64000, output=4000).model_dump())
print("mode estimated_input request_bytes median_ms")
for mode in ("pdf", "auto"):
    ms = []
    for _ in range(11):
        start = time.perf_counter()
        body, meta = decide(profile, mode, [("original", [1], data)], 180, dict(page=1))
        ms.append((time.perf_counter()-start)*1000)
    print(meta["mode"], meta["tokens"], len(db.dump(body).encode()), round(statistics.median(ms[1:]), 2))
