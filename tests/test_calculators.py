"""Подключение методик, совместный расчёт и справочник без рабочей БД."""
from contextlib import nullcontext
from datetime import date
from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import Field, ValidationError

from billing import engine
from billing.calculators import registry
from billing.calculators.base import Calculator, Parameters, Result
from billing.models import Profile
from billing.pricing import BillingError
from billing.report_data import act_data
from billing.web import create_app
from tests.test_routing_integrity import CLIENT, REQ, START, group, tariff


class DayOptions(Parameters):
    daily_rate: int = Field(gt=0)


def per_day(ctx, params):
    # Только тестовая методика, которой нужны назначенные строки трафика.
    units = len({row["day"] for row in ctx.traffic})
    price = D(params.daily_rate)
    amount = price * units
    return Result(units=units, amount=amount, explanation=f"Дней с трафиком — {units}",
                  parts=[dict(label="Дни", qty=units, price=price, amount=amount, source_count=ctx.volume)])


class Calculators(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(registry._modules))
        self.days = Calculator("per_day", "По дням", "1.2", frozenset({"messages"}),
                               per_day, DayOptions, needs_traffic=True)
        registry.register(self.days)

    def test_standard_and_explicit_profiles_match(self):
        rules = {"ALL": dict(kind="messages"), "FEE": dict(kind="fixed", act_section="support")}
        services = {"ALL": tariff("ALL"), "FEE": tariff("FEE", fixed=True)}
        auto = Profile(rules=rules)
        explicit = Profile(calculator="tiered", rules={
            "ALL": rules["ALL"], "FEE": dict(rules["FEE"], calculator="fixed")})
        def calculate(profile):
            return engine.calculate(CLIENT, services, profile, [group(written=1001)], REQ)
        self.assertEqual(calculate(auto), calculate(explicit))
        self.assertEqual(calculate(auto)["net"], D(210))

    def test_different_methods_share_one_client_without_double_counting(self):
        profile = Profile(calculator="per_day", parameters={"daily_rate": 40}, rules={
            "B": dict(kind="messages", smi=["BSM"], act_display="tiers", unit="дн.",
                      parameters={"daily_rate": 50}),
            "C": dict(kind="messages", smi=["BTM"], unit="дн."),
            "OTHER": dict(kind="messages", calculator="tiered"),
            "FEE": dict(kind="fixed", calculator="fixed", act_section="support"),
        })
        services = {code: tariff(code, fixed=code == "FEE") for code in profile.rules}
        services["B"]["first"] = date(2026, 6, 2)
        rows = [group(day=START), group(day=date(2026, 6, 3)), group(day=date(2026, 6, 3)),
                group("BTM", day=date(2026, 6, 4)), group("MVT", written=1001)]
        bill = engine.calculate(CLIENT, services, profile, rows, REQ)
        self.assertEqual([s["amount"] for s in bill["services"]], [50, 40, 200, 10])
        self.assertEqual([s["calculation"]["id"] for s in bill["services"]],
                         ["per_day", "per_day", "tiered", "fixed"])
        self.assertEqual((bill["excluded"], bill["net"], bill["vat"], bill["total"]), (1, 300, 60, 360))
        self.assertEqual(act_data(bill, REQ.model_dump())["services"]["B"][0]["count"], 2000)

    def test_unknown_incompatible_duplicate_and_invalid_config(self):
        with self.assertRaises(ValueError):
            registry.register(self.days)
        for options in [dict(calculator="unknown"), dict(calculator="fixed"),
                        dict(calculator="per_day"), dict(calculator="per_day", parameters={"daily_rate": -1}),
                        dict(parameters={"typo": 1})]:
            with self.subTest(options=options), self.assertRaises(ValidationError):
                Profile(rules={"ALL": dict(kind="messages", **options)})

    def test_bad_module_result_stops_calculation(self):
        def invalid(ctx, params):
            return dict(units=1, amount=D(10), parts=[], explanation="ошибка")
        registry.register(Calculator("invalid", "Ошибка", "1", self.days.kinds, invalid))
        profile = Profile(rules={"ALL": dict(kind="messages", calculator="invalid")})
        with self.assertRaisesRegex(BillingError, "ALL.*invalid"):
            engine.calculate(CLIENT, {"ALL": tariff("ALL")}, profile, [group()], REQ)

    def test_pages_and_read_only_directory_do_not_run_calculation(self):
        profile = Profile(rules={"ALL": dict(kind="messages")}, payer_aliases=["private"])
        client = TestClient(create_app("dummy", {"X": profile}, True), base_url="http://localhost")
        rows = [dict(code="X", name="Тест", active=True, services=[dict(code="ALL"), dict(code="NEW")])]
        with patch("billing.web.run") as run, patch.object(engine.db, "transaction", return_value=nullcontext(None)), \
                patch.object(engine.db, "client_directory", return_value=rows):
            for page in ["/", "/messages", "/flights", "/mixed", "/clients"]:
                self.assertEqual(client.get(page).status_code, 200)
            response = client.get("/api/directory")
            services = response.json()["clients"][0]["services"]
            self.assertEqual(services[0]["calculation"]["id"], "tiered")
            self.assertNotIn("calculation", services[1])
            self.assertNotIn("private", response.text)
            self.assertEqual(client.post("/api/directory", json={}).status_code, 405)
            run.assert_not_called()
