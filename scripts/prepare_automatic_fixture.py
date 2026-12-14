"""Create libraries and PDFs for the native RC3 acceptance script."""

import json
import sys
from pathlib import Path

import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import db, research


def main(base):
    base.mkdir(parents=True, exist_ok=True)
    for folder in ("primary-library","second-library"):
        root = base / folder
        db.initialize(root)
        with db.connect(root) as connection:
            research.publish(connection,{},dict(rows=[dict(path=["模拟领域","网络"]) ]))
    profile = base / "profile"
    profile.mkdir()
    (profile/"profile.json").write_text(json.dumps({"library":str(base/"primary-library")}), encoding="utf-8")
    for name in ("History","Fresh","Failure","Recovery","After close"):
        with pymupdf.open() as document:
            page = document.new_page()
            rows = [
                (64, f"{name} Synthetic Networks Research", 17, "hebo"),
                (120, "Abstract", 12, "hebo"),
                (145, "This synthetic abstract discusses network methods for offline testing.", 10, "helv"),
                (175, "Keywords: network; offline", 10, "helv"),
                (240, "1 Introduction", 12, "hebo"),
                (265, "PRIVATE_BODY_MARKER kept in the synthetic library.", 10, "helv"),
                (305, "References", 12, "hebo"),
                (330, "Fixture reference never sent to a model.", 10, "helv"),
            ]
            for y, value, size, font in rows:
                page.insert_text((70,y),value,fontsize=size,fontname=font)
            document.save(base/(name+".pdf"))


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
