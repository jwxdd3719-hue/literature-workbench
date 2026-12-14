"""Desktop-owned tariff enrollment and persistent shared-ledger identity."""

import re
from dataclasses import asdict

from pydantic import BaseModel, Field

from .errors import invalid_if
from .research_meter import Ledger, Rate


class TariffInput(BaseModel):
    revision: str = Field(min_length=1, max_length=120)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    maximum: int = Field(gt=0, le=10**15)
    monthly: int = Field(gt=0, le=10**15)
    requests: int = Field(gt=0, le=10**7)
    valid_until: int
    output_tokens: int = Field(gt=0, le=32768)


def load(profile, gateway):
    ledger = Ledger(profile.path / "research-ledger.sqlite3")
    ledger.identity = profile.data.get("research_ledger_identity")
    gateway.ledger = ledger
    gateway.rates = {}
    for item in profile.data.get("research_tariffs", []):
        gateway.rates[(item["connection_id"],item["version"],item["model"])] = Rate(**item["rate"])


def save(profile, gateway, binding, form):
    invalid_if(not re.fullmatch(r"[A-Z]{3}", form.currency) or not form.revision.strip(), "请输入币种与可核对的费率来源。")
    rate = Rate(**form.model_dump(),request_cap=form.maximum)
    rate.check()
    invalid_if(rate.maximum > rate.monthly, "共享月额度至少需要覆盖一次请求上限。")
    gateway.catalog.resolve_primary(binding, gateway.settings)
    records = profile.data.get("research_tariffs", [])
    selected = binding.model_dump()
    others = [item for item in records if any(item[key]!=value for key,value in selected.items())]
    if any(item["connection_id"] == binding.connection_id and item["rate"]["currency"] == rate.currency
           and (item["rate"]["monthly"],item["rate"]["requests"]) != (rate.monthly,rate.requests)
           for item in others):
        raise ValueError("同一连接及币种使用统一的共享月度额度。请沿用该连接已保存的共享额度。")
    ledger = gateway.ledger
    if not ledger.identity:
        invalid_if(ledger.path.exists() or records, "共享账本关联缺失，请恢复原账本及桌面配置。")
        profile.update(research_ledger_identity=ledger.provision())
    else:
        ledger.assert_ready()
    profile.update(research_tariffs=[*others,selected | {"rate":asdict(rate)}])
    load(profile,gateway)
