"""Opt-in failure evidence outside libraries, backups, reports and compiler input."""
import ctypes
import json
import re
import time
from ctypes import wintypes
from uuid import uuid4


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def crypt(data, decrypt=False):
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.c_void_p))
    result = Blob()
    api = ctypes.WinDLL("crypt32", use_last_error=True)
    fn = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(result.data, 0, result.size)
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def files(settings, run=None):
    if not settings.diagnostics_dir: return []
    folder = settings.diagnostics_dir.parent / "translation-private"
    if run is not None and not re.fullmatch("[a-f0-9]{32}",run):
        return []
    found = []
    for path in folder.glob((run or "*")+"-*.dpapi"):
        if time.time()-path.stat().st_mtime >= 86400:
            path.unlink(missing_ok=True)
        else:
            found.append(path)
    return found


def retain(settings, run, item, raw, cleaned):
    folder = settings.diagnostics_dir.parent / "translation-private"
    folder.mkdir(parents=True, exist_ok=True)
    payload = dict(id=item["id"], page=item["page"], candidate=raw, cleaned=cleaned)
    (folder / f"{run}-{uuid4().hex}.dpapi").write_bytes(crypt(json.dumps(payload).encode()))


def read(settings, run, delete):
    result = []
    for path in files(settings,run):
        if delete:
            path.unlink(missing_ok=True)
        else:
            result.append(json.loads(crypt(path.read_bytes(), True)))
    return result
