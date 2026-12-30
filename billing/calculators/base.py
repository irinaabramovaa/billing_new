"""Общий контракт расчётных модулей. Денежные результаты передаются в рублях."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Annotated, Callable, Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..pricing import ZERO


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


@dataclass(frozen=True)
class Context:
    code: str
    kind: str
    service: Mapping
    volume: int | None
    unit: str
    rate: Decimal
    currency: str
    start: date
    end: date
    traffic: tuple[Mapping, ...] = ()


Money = Annotated[Decimal, Field(ge=0, decimal_places=2, allow_inf_nan=False)]


class Part(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    label: str = Field(min_length=1)
    qty: int | None = Field(ge=0)
    price: Decimal | None = Field(ge=0, allow_inf_nan=False)
    amount: Money
    # Для нестандартного распределения объёма по строкам приложения.
    source_count: int | None = Field(default=None, ge=0)

    def as_line(self):
        return self.model_dump(exclude={"source_count"} if self.source_count is None else set())


class Result(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    units: int = Field(ge=0)
    parts: list[Part]
    amount: Money
    explanation: str = Field(min_length=1)

    @model_validator(mode="after")
    def reconcile(self):
        if sum((part.amount for part in self.parts), ZERO) != self.amount:
            raise ValueError("Сумма частей не совпадает с начислением.")
        if sum(part.qty or 0 for part in self.parts) != self.units:
            raise ValueError("Количество единиц не совпадает с детализацией.")
        return self


@dataclass(frozen=True)
class Calculator:
    id: str
    title: str
    version: str
    kinds: frozenset[str]
    calculate: Callable[[Context, Parameters], Result]
    parameters: type[Parameters] = Parameters
    needs_traffic: bool = False
