"""Offline verifier for an isolated Windows preview build. No executable is started."""
from pathlib import Path
import hashlib
import json
import sys
import zipfile


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.release_info import VERSION, CANDIDATE


def identity():
    paths = ["requirements.txt", "requirements-desktop.txt", "scripts/build-desktop.ps1",
             "scripts/verify_preview.py"]
    for name in ("app", "migrations", "windows"):
        paths.extend(f.relative_to(ROOT).as_posix() for f in (ROOT/name).rglob("*")
                     if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc")
    rows = [name + " " + sha(ROOT/name).upper() for name in sorted(paths)]
    digest = hashlib.sha256("\n".join(rows).encode()).hexdigest()
    return dict(version=VERSION, candidate=CANDIDATE, source_sha256=digest, build=digest[:12])


def verify(p, version=VERSION, candidate=CANDIDATE, source=None):
    dest = p/"dist"
    expected = identity()
    for key, value in (("version", version), ("candidate", candidate), ("source_sha256", source)):
        if value is not None and value != expected[key]:
            raise ValueError(f"Wrong expected {key}: {value}")
    meta = json.loads((p/"release.json").read_text(encoding="utf-8-sig"))
    for key, value in expected.items():
        if meta.get(key) != value:
            raise ValueError(f"Manifest mismatch: {key}, expected {value}")
    setup = p/f"LiteratureWorkbench-{meta['version']}-Windows-x64-Setup.exe"
    if sha(setup) != Path(str(setup)+".sha256").read_text().strip():
        raise ValueError("Installer SHA-256 mismatch")
    internal = dest/"LiteratureWorkbench/_internal"
    if sha(internal/"release.json") != sha(p/"release.json"):
        raise ValueError("Embedded manifest mismatch")
    resources=[]
    for folder in ("app/static","app/templates","migrations"):
        for f in (ROOT/folder).rglob("*"):
            if f.is_file():
                if sha(f) != sha(internal/f.relative_to(ROOT)):
                    raise ValueError(f"Resource mismatch: {f}")
                resources.append(f)
    files=sorted(f for f in dest.rglob("*") if f.is_file())
    for f in files:
        assert f.name not in (".env","profile.json")
        assert f.suffix.lower() not in (".pdf",".sqlite",".sqlite3",".db")
        if f.suffix.lower()==".zip":
            assert f==internal/"base_library.zip"
            with zipfile.ZipFile(f) as lib:
                assert all(name.endswith(".pyc") for name in lib.namelist())
    data=(internal.parent/"LiteratureWorkbench.exe").read_bytes()
    offset=int.from_bytes(data[60:64],"little")
    assert data[offset:offset+6]==b"PE\0\0\x64\x86"
    print(meta["build"],len(files),"files",len(resources),"resources",sha(setup))
    (p/"dist.sha256").write_text("".join(sha(f)+"  "+f.relative_to(dest).as_posix()+"\n" for f in files),encoding="utf8")


if __name__=="__main__":
    if not __debug__:
        raise RuntimeError("Run without optimization.")
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", nargs="?", type=Path)
    parser.add_argument("--metadata", action="store_true")
    parser.add_argument("--version", default=VERSION)
    parser.add_argument("--candidate", default=CANDIDATE)
    parser.add_argument("--source")
    args = parser.parse_args()
    if args.metadata:
        print(json.dumps(identity()))
    elif args.directory:
        verify(args.directory, args.version, args.candidate, args.source)
    else:
        parser.error("Supply a release directory or --metadata")

