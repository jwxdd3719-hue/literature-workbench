"""Read frozen synthetic evidence only. No profile, service or library is opened."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import tex_planning as planning
from app.pdf import tex_writer


def replay(item, candidate):
    if candidate is None:
        return ["MISSING"]
    try:
        text=tex_writer.validate_fragment(item, candidate)
    except ValueError as exc:
        return ["NO_CHINESE" if "中文" in str(exc) else "MARKER" if "标记" in str(exc) else "TEX"]
    return planning.content_metrics(item,text)["hits"]


def main(path):
    batch=json.loads(path.read_text(encoding="utf8").splitlines()[1])
    candidates={i["id"]:i["tex"] for i in batch["candidates"]}
    found={}
    for n,entry in enumerate(batch["inputs"],1):
        item=dict(source=entry["source"],kind="body",markers={})
        raw=candidates.get(entry["id"])
        hits=replay(item,raw)
        if hits:
            found[n]=hits
            print(n,entry["id"],hits)
            assert replay(item,"该合成示例用于本地测试。")==[]
            if n==13:
                changed=item|dict(source="A different synthetic passage.")
                assert replay(changed,raw)==[]
                print("Changed source only, COPY no longer triggered")
    assert found=={2:["NO_CHINESE"],11:["MARKER"],13:["COPY"],14:["MISSING"]}
    print("Reproduced all four diagnoses. Changed candidate only, four accepted.")


if __name__=="__main__":
    main(Path(sys.argv[1]))
