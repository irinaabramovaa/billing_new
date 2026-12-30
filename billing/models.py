from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from .calculators.registry import lookup, resolve
from .pricing import BillingError


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


ClientCode = Annotated[str, Field(min_length=1, max_length=10, pattern=r"^[a-zA-Z0-9_-]+$")]
MAX_CLIENTS = 100


class Request(Strict):
    start: date
    end: date
    clients: list[ClientCode] = Field(min_length=1, max_length=MAX_CLIENTS)
    usd_rate: Decimal | None = Field(default=None, gt=0, decimal_places=6, max_digits=15)
    vat_percent: Decimal = Field(ge=0, le=100, decimal_places=2)

    @model_validator(mode="after")
    def check_request(self):
        if self.start > self.end:
            raise ValueError("Начало периода позже окончания.")
        if self.start.replace(day=1) != self.end.replace(day=1):
            raise ValueError("Пакеты и абонентские платежи считаются в пределах одного месяца.")
        if len(set(self.clients)) != len(self.clients) or not all(self.clients):
            raise ValueError("Выберите неповторяющиеся коды плательщиков.")
        return self


class Rule(Strict):
    kind: Literal["messages", "symbols", "connection", "address", "fixed"]
    calculator: str | None = Field(default=None, min_length=1)
    parameters: dict = Field(default_factory=dict)
    smi: list[str] = Field(default_factory=list)
    gateway: str | None = None
    group: str | None = None
    currency: Literal["RUB", "USD"] = "RUB"
    display: Literal["single", "tiers"] = "single"
    act_display: Literal["single", "tiers"] | None = None
    act_title: str | None = None
    act_section: Literal["vvl", "support"] | None = None
    title: str | None = None
    unit: str = "пак."

    @model_validator(mode="after")
    def validate_rule(self):
        if self.act_section and self.kind != "fixed":
            raise ValueError("Раздел вручную назначается только дополнительным фиксированным услугам.")
        if self.kind in ("address", "symbols") and not self.gateway:
            raise ValueError("Укажите sita_gateway_address.")
        if self.kind in ("connection", "address", "symbols") and not self.group:
            raise ValueError("Укажите группу подключения МВЛ.")
        if self.kind != "messages" and self.smi:
            raise ValueError("SMI задаются только для групп сообщений.")
        if self.gateway:
            self.gateway = self.gateway.upper()
        self.smi = [v.upper() for v in self.smi]
        if any(any(c.isspace() and c != " " for c in smi) for smi in self.smi):
            raise ValueError("Код SMI содержит недопустимые пробельные символы.")
        return self


class Profile(Strict):
    calculator: str = Field(default="standard", min_length=1)
    parameters: dict = Field(default_factory=dict)
    contract: str = ""
    act_format: Literal["docx", "xlsx"] = "docx"
    double_signature: bool = False
    payer_aliases: list[str] = Field(default_factory=list)
    rules: dict[str, Rule] = Field(min_length=1)

    @model_validator(mode="after")
    def check_calculators(self):
        if self.calculator != "standard":
            lookup(self.calculator)
        elif self.parameters:
            raise ValueError("Для standard параметры задаются в правилах услуг.")
        for code, rule in self.rules.items():
            try:
                resolve(self, rule)
            except BillingError as exc:
                raise ValueError(f"{code} — {exc}") from exc
        return self


def profiles(path: Path):
    return TypeAdapter(dict[str, Profile]).validate_json(path.read_bytes())
