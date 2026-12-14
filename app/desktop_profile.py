"""Windows desktop profile and Windows Credential Manager integration."""

import ctypes
import hashlib
import json
import os
from copy import deepcopy
from ctypes import wintypes
from pathlib import Path

from .errors import invalid_if
from .config import Settings
from .exports import atomic_write
from .model_connections import ModelConnections


PROFILE_FOLDER = "LiteratureWorkbench-220-RC15"


class Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
    ]


class DesktopProfile:
    def __init__(self, path):
        self.path = path.resolve()
        fingerprint = hashlib.sha256(str(self.path).casefold().encode()).hexdigest()[:24]
        self.target = f"LiteratureWorkbench/Model/{fingerprint}"
        self.file = self.path / "profile.json"
        self.data = json.loads(self.file.read_text(encoding="utf-8")) if self.file.is_file() else {}
        self.wincred = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        self.wincred.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                            ctypes.POINTER(ctypes.POINTER(Credential))]
        self.wincred.CredWriteW.argtypes = [ctypes.POINTER(Credential), wintypes.DWORD]
        self.wincred.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        self.wincred.CredFree.argtypes = [ctypes.c_void_p]
        self.wincred.CredFree.restype = None
        self.connections = ModelConnections(self)

    def key(self, target=None):
        pointer = ctypes.POINTER(Credential)()
        if not self.wincred.CredReadW(target or self.target, 1, 0, ctypes.byref(pointer)):
            if ctypes.get_last_error() == 1168:
                return ""
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            blob = pointer.contents
            return ctypes.string_at(blob.CredentialBlob, blob.CredentialBlobSize).decode("utf-8")
        finally:
            self.wincred.CredFree(pointer)

    def store_key(self, value, target=None):
        target = target or self.target
        if not value:
            if not self.wincred.CredDeleteW(target, 1, 0) and ctypes.get_last_error() != 1168:
                raise ctypes.WinError(ctypes.get_last_error())
            return
        encoded = value.encode("utf-8")
        invalid_if(len(encoded) > 2560, "API Key 超出 Windows 凭据的长度限制。")
        buffer = (ctypes.c_ubyte * len(encoded)).from_buffer_copy(encoded)
        credential = Credential(Type=1, TargetName=target, CredentialBlobSize=len(encoded),
                                CredentialBlob=buffer, Persist=2, UserName="Literature Workbench")
        try:
            if not self.wincred.CredWriteW(ctypes.byref(credential), 0):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            ctypes.memset(buffer, 0, len(encoded))

    def update(self, **fields):
        updated = self.data | fields
        atomic_write(self.file, json.dumps(updated, ensure_ascii=False, indent=2).encode("utf-8"))
        self.data = updated

    def settings(self, root):
        return self.connections.default_settings(Settings(data_dir=Path(root), diagnostics_dir=self.path / "diagnostics" / "translation"))

    def legacy_model_profile(self):
        local = Path(os.environ["LOCALAPPDATA"]).resolve()
        if self.path != local / PROFILE_FOLDER or self.connections._records()[0]:
            return None
        for name in ("LiteratureWorkbench-220-RC14","LiteratureWorkbench-220-RC13","LiteratureWorkbench-220-RC12","LiteratureWorkbench-220-RC11","LiteratureWorkbench-220-RC10","LiteratureWorkbench-220-RC2","LiteratureWorkbench-220-Development","LiteratureWorkbench"):
            source = local / name
            if (source / "profile.json").is_file():
                legacy = DesktopProfile(source)
                if any(item["has_key"] for item in legacy.connections.options()):
                    return legacy
        return None

    def can_import_models(self):
        try:
            return self.legacy_model_profile() is not None
        except (OSError,ValueError):
            return False

    def import_models(self):
        legacy = self.legacy_model_profile()
        invalid_if(legacy is None, "没有可复用的旧版模型配置，或当前已有连接。")
        records, default = legacy.connections._records()
        available = [item["connection_id"] for item in legacy.connections.options() if item["has_key"]]
        default = default if default in available else available[0]
        records = deepcopy({key:value for key,value in records.items() if not value.get("deleted")})
        written = []
        try:
            for identifier, record in records.items():
                for entry in record["versions"]:
                    original = legacy.connections._target(identifier,entry)
                    value = legacy.key(original)
                    entry.pop("legacy_key",None)
                    target = self.connections._target(identifier,entry)
                    previous = self.key(target)
                    invalid_if(previous and previous != value, "当前配置存在同名凭据，请使用模型设置手动选择连接。")
                    if value and not previous:
                        self.store_key(value,target)
                        written.append(target)
            roles = {}
            for role in ("primary","translation","understanding","final_review"):
                binding = legacy.connections.preference(role)
                if binding and binding.connection_id in available:
                    latest = records[binding.connection_id]["versions"][-1]
                    if binding.version == latest["version"] and binding.model in latest["models"]:
                        roles[role] = binding.model_dump()
            self.update(model_connections=records,default_model_connection=default,model_roles=roles)
        except (OSError,ValueError):
            for target in written:
                self.store_key("",target)
            raise
        return default

    def model(self, base_url, model_name, key, clear):
        current = next((item for item in self.connections.options() if item["is_default"]), None)
        if not base_url.strip() and not model_name.strip() and clear and current:
            self.connections.remove(current["connection_id"])
            return
        self.connections.save(current["connection_id"] if current else None,
                              name=current["name"] if current else "默认连接", base_url=base_url,
                              models=[model_name], key=key, clear=clear, make_default=True)
