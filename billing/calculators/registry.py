"""Профиль выбирает только явно зарегистрированные серверные модули."""
import re

from pydantic import ValidationError

from ..pricing import BillingError
from .base import Calculator
from .standard import FIXED, TIERED

_modules: dict[str, Calculator] = {}


def register(module: Calculator):
    if not re.fullmatch(r"[a-z][a-z0-9_]*", module.id) or module.id == "standard":
        raise ValueError(f"Недопустимый идентификатор методики {module.id!r}.")
    if module.id in _modules:
        raise ValueError(f"Методика {module.id} уже зарегистрирована.")
    _modules[module.id] = module


register(TIERED)
register(FIXED)


def lookup(name):
    if name not in _modules:
        raise BillingError(f"Неизвестная методика расчёта {name!r}.")
    return _modules[name]


def resolve(profile, rule):
    name = rule.calculator or profile.calculator
    if name == "standard":
        name = TIERED.id if rule.kind in TIERED.kinds else FIXED.id
    module = lookup(name)
    if rule.kind not in module.kinds:
        raise BillingError(f"Методика {name} не поддерживает вид услуги {rule.kind}.")
    defaults = profile.parameters if rule.calculator in (None, profile.calculator) else {}
    try:
        params = module.parameters.model_validate(defaults | rule.parameters)
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, error["loc"])) for error in exc.errors())
        raise BillingError(f"Проверьте параметры методики {name}: {fields}.") from exc
    return module, params
