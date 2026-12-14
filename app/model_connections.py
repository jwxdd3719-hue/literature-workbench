"""Versioned OpenAI-compatible endpoints with credentials stored by the desktop profile."""

from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .errors import invalid_if
from .config import Settings
from .model_client import EFFORT_LABELS, MODEL_ERRORS, ModelError, model_capability, reasoning_view


class ModelBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    connection_id: str = Field(min_length=1, max_length=100)
    version: int = Field(ge=1)
    model: str = Field(min_length=1, max_length=150)
    reasoning_effort: str | None = Field(default=None, max_length=20, exclude_if=lambda value: value is None)

    def identity(self):
        return self.model_dump(exclude={"reasoning_effort"})


def settings_binding(settings):
    if settings and settings.model_connection_id:
        return ModelBinding(connection_id=settings.model_connection_id, version=settings.model_connection_version,
                            model=settings.model_name, reasoning_effort=settings.model_reasoning_effort).model_dump_json()
    return None


def task_settings(catalog, settings, snapshot):
    if catalog and snapshot:
        return catalog.resolve(ModelBinding.model_validate_json(snapshot), settings)
    return replace(settings, model_reasoning_effort=None)


def normalize_endpoint(value):
    value = value.strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.port == 0 or
                parsed.username or parsed.password or parsed.query or parsed.fragment or
                any(character.isspace() for character in value)):
            raise ValueError
    except ValueError:
        raise ValueError("请输入有效的模型 Base URL，可包含 /v1。") from None
    return value


class ModelConnections:
    def __init__(self, profile=None, settings=None):
        self.profile = profile
        self.settings = settings

    def _records(self):
        if self.profile is None:
            settings = self.settings
            if not settings or not settings.model_base_url or not settings.model_name:
                return {}, None
            identifier = "environment-" + sha256(settings.model_base_url.encode()).hexdigest()[:24]
            return {identifier: {"name": "默认连接", "versions": [{
                "version": 1, "base_url": settings.model_base_url, "models": [settings.model_name],
            }]}}, identifier
        data = self.profile.data
        if "model_connections" in data:
            return data["model_connections"], data.get("default_model_connection")
        if not data.get("base_url") or not data.get("model_name"):
            return {}, None
        return {"legacy-default": {"name": "默认连接", "versions": [{
            "version": 1, "base_url": data["base_url"], "models": [data["model_name"]], "legacy_key": True,
        }]}}, "legacy-default"

    def _target(self, identifier, version):
        if version.get("legacy_key"):
            return self.profile.target
        return f"{self.profile.target}/{identifier}/{version['version']}"

    def _key(self, identifier, version):
        if self.profile is None:
            return self.settings.model_api_key
        return self.profile.key(self._target(identifier, version))

    def options(self, *, include_history=False):
        records, default = self._records()
        options = []
        for identifier, record in records.items():
            if record.get("deleted"):
                continue
            latest = record["versions"][-1]
            option = {"connection_id": identifier, "name": record["name"],
                      "version": latest["version"], "base_url": latest["base_url"],
                      "models": latest["models"], "has_key": bool(self._key(identifier, latest)),
                      "is_default": identifier == default}
            if include_history:
                option["history"] = [{"version": entry["version"], "base_url": entry["base_url"],
                                      "models": entry["models"], "has_key": bool(self._key(identifier, entry))}
                                     for entry in reversed(record["versions"][:-1])]
            options.append(option)
        return options

    def preference(self, role):
        """Only explicit choices override existing bindings. Never infer a different provider."""
        raw = self.profile.data.get("model_roles", {}).get(role) if self.profile else None
        return ModelBinding.model_validate(raw) if raw else None

    def role_choices(self):
        records, default = self._records()
        fallback = None
        if default:
            version = records[default]["versions"][-1]
            fallback = ModelBinding(connection_id=default, version=version["version"], model=version["models"][0])
        return {role: self.preference(role) or (self.preference('translation') if role in ('understanding','final_review') else None) or fallback for role in ("primary", "translation", "understanding", "final_review")}

    def select_role(self, role, binding):
        records, _ = self._records()
        record = records.get(binding.connection_id)
        if role not in ("primary", "translation", "understanding", "final_review") or not record or record.get("deleted"):
            raise ValueError("连接已变更，请重新选择。")
        version = record["versions"][-1]
        invalid_if(binding.version != version["version"] or binding.model not in version["models"], "模型列表已变更，请刷新后重选。")
        invalid_if(not self._key(binding.connection_id, version), "请先在设置中为该连接保存 API Key。")
        roles = dict(self.profile.data.get("model_roles", {}))
        roles[role] = binding.identity()
        self.profile.update(model_roles=roles)

    def snapshot(self, role, binding):
        if binding is None:
            return None
        preferences = self.profile.data.get("model_efforts", {}).get(role, {}) if self.profile else {}
        effort = preferences.get(self._preference_key(binding))
        return binding.model_copy(update={"reasoning_effort": effort})

    @staticmethod
    def _preference_key(binding):
        return f"{binding.connection_id}/{binding.version}/{binding.model}"

    def primary_binding(self):
        return self.snapshot("primary", self.role_choices()["primary"])

    def effort_choices(self):
        result = {}
        for role, binding in self.role_choices().items():
            if binding is None:
                result[role] = None
                continue
            try:
                record, entry = self._version(binding)
            except ModelError:
                result[role] = None
                continue
            if entry != record["versions"][-1] or binding.model not in entry["models"]:
                result[role] = None
                continue
            capability = model_capability(entry["base_url"], binding.model)
            saved = self.snapshot(role, binding)
            options = ("legacy", *capability["efforts"])
            result[role] = {"selection": saved.reasoning_effort or "legacy", "capability": capability,
                            "options": [{"value": value, "label": EFFORT_LABELS[value]} for value in options]}
        return result

    def reasoning(self, binding, output_name):
        _, entry = self._version(binding)
        settings = Settings(data_dir=None, model_base_url=entry["base_url"], model_name=binding.model,
                        model_reasoning_effort=binding.reasoning_effort)
        return reasoning_view(settings, output_name)

    def select_effort(self, role, binding, previous, effort, confirmed):
        invalid_if(self.role_choices().get(role) != binding, "当前模型已变化，请刷新后重新选择。")
        state = self.effort_choices()[role]
        invalid_if(not state or state["selection"] != previous, "思考强度已变化，请刷新后重新选择。")
        if effort not in {item["value"] for item in state["options"]}:
            raise ValueError(MODEL_ERRORS["MODEL_REASONING"])
        if effort == previous:
            return
        old = self.snapshot(role, binding)
        updated = binding.model_copy(update={"reasoning_effort": None if effort == "legacy" else effort})
        fields = {}
        if role == "primary":
            try:
                old_parameters = self.reasoning(old, "Answers")["parameters"]
            except ModelError:
                old_parameters = None
            if old_parameters != self.reasoning(updated, "Answers")["parameters"]:
                invalid_if(not confirmed, "请确认暂停自动分析并重新核对费用与授权。")
                fields["primary_effort_revision"] = self.effort_revision() + 1
        preferences = deepcopy(self.profile.data.get("model_efforts", {}))
        choices = preferences.setdefault(role, {})
        key = self._preference_key(binding)
        if updated.reasoning_effort is None:
            choices.pop(key, None)
        else:
            choices[key] = updated.reasoning_effort
        self.profile.update(model_efforts=preferences, **fields)

    def effort_revision(self):
        return self.profile.data.get("primary_effort_revision", 0) if self.profile else 0

    def default_settings(self, base_settings):
        if (chosen := self.preference("primary")):
            try:
                return self.resolve_primary(self.snapshot("primary", chosen), base_settings)
            except ModelError:
                return replace(base_settings,model_base_url="",model_name="",model_api_key="",
                           model_connection_id=None,model_connection_version=None,model_reasoning_effort=None)
        records, default = self._records()
        if default is None:
            return base_settings
        version = records[default]["versions"][-1]
        binding = ModelBinding(connection_id=default, version=version["version"], model=version["models"][0])
        return self._settings(self.snapshot("primary", binding), version, base_settings)

    def bindings(self, translation=None, review=None):
        records, default = self._records()
        if translation is None:
            translation = self.translation_preference()
        if translation is None:
            if default is None:
                raise ModelError("MODEL_REBIND_REQUIRED")
            version = records[default]["versions"][-1]
            translation = ModelBinding(connection_id=default, version=version["version"], model=version["models"][0])
        review = translation if review is None else review
        for binding in (translation, review):
            _, version = self._version(binding)
            if binding.model not in version["models"] or not self._key(binding.connection_id, version):
                raise ModelError("MODEL_REBIND_REQUIRED")
        return self.snapshot("translation", translation), self.snapshot("translation", review)

    def translation_preference(self):
        if (binding := self.preference("translation")):
            self._current_version(binding)
        return binding

    def _version(self, binding, *, include_deleted=False):
        records, _ = self._records()
        record = records.get(binding.connection_id)
        if record and (include_deleted or not record.get("deleted")):
            for version in record["versions"]:
                if version["version"] == binding.version:
                    return record, version
        raise ModelError("MODEL_REBIND_REQUIRED")

    def _settings(self, binding, version, base_settings):
        return replace(base_settings, model_base_url=version["base_url"], model_name=binding.model,
                       model_api_key=self._key(binding.connection_id, version),
                       model_connection_id=binding.connection_id, model_connection_version=binding.version,
                       model_reasoning_effort=binding.reasoning_effort)

    def resolve(self, binding, base_settings, *, current=False):
        version = self._current_version(binding) if current else self._version(binding)[1]
        settings = self._settings(binding, version, base_settings)
        if not settings.model_configured:
            raise ModelError("MODEL_REBIND_REQUIRED")
        return settings

    def _current_version(self, binding):
        record, entry = self._version(binding)
        if entry != record["versions"][-1] or binding.model not in entry["models"]:
            raise ModelError("MODEL_REBIND_REQUIRED")
        return entry

    def resolve_primary(self, binding, base_settings):
        return self.resolve(binding, base_settings, current=True)

    def ready(self, binding, base_settings):
        try:
            self.resolve(binding, base_settings)
        except ModelError:
            return False
        return True

    def describe(self, binding, base_settings):
        try:
            record, version = self._version(binding, include_deleted=True)
            name, base_url = record["name"], version["base_url"]
        except ModelError:
            name, base_url = None, None
        return binding.model_dump() | {"name": name, "base_url": base_url,
                                       "ready": self.ready(binding, base_settings)}

    def _persist(self, records, default):
        self.profile.update(model_connections=records, default_model_connection=default)

    def save(self, identifier, *, name, base_url, models, key, clear=False, make_default=False):
        base_url = normalize_endpoint(base_url)
        name = name.strip()
        models = list(dict.fromkeys(model.strip() for model in models if model.strip()))
        invalid_if(not name or not models, "请输入连接名称及至少一个模型。")
        records, default = self._records()
        if any(item_id != identifier and not item.get("deleted") and item["name"].casefold() == name.casefold()
               for item_id, item in records.items()):
            raise ValueError("已有同名模型连接。")
        records = deepcopy(records)
        if identifier is None:
            identifier = uuid4().hex
            record = {"name": name, "versions": []}
            records[identifier] = record
        elif identifier in records and not records[identifier].get("deleted"):
            record = records[identifier]
        else:
            raise ValueError("模型连接不存在。")
        record["name"] = name
        versions = record["versions"]
        if not versions or versions[-1]["base_url"] != base_url:
            versions.append({"version": len(versions) + 1, "base_url": base_url, "models": models})
        else:
            versions[-1]["models"] = models
        current = versions[-1]
        target = self._target(identifier, current)
        previous_key = self.profile.key(target)
        updated_key = "" if clear else key.strip() or previous_key
        if updated_key != previous_key:
            self.profile.store_key(updated_key, target)
        try:
            self._persist(records, identifier if make_default or default is None else default)
        except OSError:
            if updated_key != previous_key:
                self.profile.store_key(previous_key, target)
            raise
        return identifier

    def set_credential(self, identifier, version, *, key, clear):
        records, _ = self._records()
        record = records.get(identifier)
        if record and not record.get("deleted"):
            for entry in record["versions"]:
                if entry["version"] == version:
                    new_key = key.strip()
                    if clear or new_key:
                        self.profile.store_key("" if clear else new_key, self._target(identifier, entry))
                    return identifier
        raise ValueError("模型连接版本不存在。")

    def remove(self, identifier):
        records, default = self._records()
        records = deepcopy(records)
        record = records.get(identifier)
        invalid_if(record is None or record.get("deleted"), "模型连接不存在。")
        record["deleted"] = True
        cleared = []
        try:
            for version in record["versions"]:
                target = self._target(identifier, version)
                if (key := self.profile.key(target)):
                    self.profile.store_key("", target)
                    cleared.append((target, key))
            replacement = next((item_id for item_id, item in records.items() if not item.get("deleted")), None)
            self._persist(records, replacement if identifier == default else default)
        except OSError:
            for target, key in cleared:
                self.profile.store_key(key, target)
            raise
