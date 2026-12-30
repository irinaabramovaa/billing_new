"""Повторная валидация custom-результатов и денежные пределы расчёта."""
from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from billing import engine, repository as db
from billing.calculators import registry
from billing.calculators.base import Calculator, MAX_MONEY, Part, Result
from billing.demo import sandbox
from billing.models import Profile, profiles
from billing.pricing import BillingError
from billing.snapshots import Snapshots
from billing.web import create_app
from tests.test_calculation import request
from tests.test_routing_integrity import CLIENT, REQ, tariff


def result_for(amount=D("10.00")):
    return Result(units=1, amount=amount, explanation="Учебный расчёт", parts=[
        Part(label="Плата", qty=1, price=D("10.123456"), amount=amount),
    ])


def register_calculator(callback):
    registry.register(Calculator("boundary_test", "Учебная методика", "1.0",
                                 frozenset({"fixed", "messages"}), callback))


class Revalidation(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(registry._modules))
        self.value = result_for()
        register_calculator(lambda ctx, params: self.value)
        self.profile = Profile(rules={"FEE": dict(kind="fixed", calculator="boundary_test")})

    def calculate(self):
        return engine.calculate(CLIENT, {"FEE": tariff("FEE", fixed=True)}, self.profile, [], REQ)

    def test_returned_mutated_result_and_nested_amount_rejected(self):
        # При согласованном изменении обеих сумм простой check sum(parts)==amount
        # недостаточен. Повторно проверяем каждое поле уже существующих моделей.
        for amount in (D("-1"), D("0.001"), D("NaN"), D("Infinity"), MAX_MONEY + D("0.01")):
            with self.subTest(amount=amount):
                self.value = result_for()
                self.value.amount = amount
                self.value.parts[0].amount = amount
                with self.assertRaises(BillingError):
                    self.calculate()

    def test_nested_fields_revalidated_even_if_totals_match(self):
        for field, value in (("price", D("-0.01")), ("price", D("NaN")),
                             ("qty", -1), ("label", ""), ("source_count", -1)):
            with self.subTest(field=field):
                self.value = result_for()
                setattr(self.value.parts[0], field, value)
                if field == "qty":
                    self.value.units = -1
                with self.assertRaises(BillingError):
                    self.calculate()

    def test_changed_parts_list_and_root_fields_rejected(self):
        self.value.parts.clear()
        with self.assertRaises(BillingError):
            self.calculate()
        self.value = result_for()
        self.value.explanation = ""
        with self.assertRaises(BillingError):
            self.calculate()
        self.value = result_for()
        self.value.parts[0].label = "SYNTHETIC_PRIVATE_SENTINEL"
        self.value.parts[0].amount = "SYNTHETIC_PRIVATE_SENTINEL"
        with self.assertRaises(BillingError) as caught:
            self.calculate()
        self.assertNotIn("SYNTHETIC_PRIVATE_SENTINEL", str(caught.exception))

    def test_valid_existing_models_and_precise_price_accepted(self):
        bill = self.calculate()
        self.assertEqual((bill["net"], bill["vat"], bill["total"]), (D(10), D(2), D(12)))
        self.assertEqual(bill["services"][0]["parts"][0]["price"], D("10.123456"))
        # Результат на границе отделён от объекта custom module и его Part.
        checked = Result.model_validate(self.value)
        self.assertIsNot(checked, self.value)
        self.assertIsNot(checked.parts[0], self.value.parts[0])
        self.value.parts[0].amount = D("-1")
        self.assertEqual(checked.parts[0].amount, D(10))
        self.assertEqual(bill["services"][0]["parts"][0]["amount"], D(10))


class MoneyBoundaries(TestCase):
    def fixed(self, *amounts, vat=D(0), currency="RUB"):
        services = {f"F{i}": dict(tariff(f"F{i}", fixed=True), amount=amount)
                    for i, amount in enumerate(amounts)}
        profile = Profile(rules={code: dict(kind="fixed", currency=currency) for code in services})
        return engine.calculate(CLIENT, services, profile, [], REQ.model_copy(update={"vat_percent": vat}))

    def test_exact_numeric_15_2_boundary_is_accepted(self):
        self.assertEqual(MAX_MONEY, D("9999999999999.99"))
        bill = self.fixed(MAX_MONEY)
        self.assertEqual((bill["net"], bill["vat"], bill["total"]), (MAX_MONEY, D(0), MAX_MONEY))
        self.assertEqual(bill["services"][0]["parts"][0]["amount"], MAX_MONEY)

    def test_service_limit_including_converted_monthly_fee(self):
        with self.assertRaisesRegex(BillingError, "допустимой денежной суммы"):
            self.fixed(MAX_MONEY + D("0.01"))
        # Сама ставка допустима для БД; после конвертации начисление уже нет.
        with self.assertRaisesRegex(BillingError, "допустимой денежной суммы"):
            self.fixed(MAX_MONEY, currency="USD")

    def test_client_net_and_gross_checked_separately(self):
        with self.assertRaisesRegex(BillingError, "денежные пределы"):
            self.fixed(MAX_MONEY, D("0.01"))
        with self.assertRaisesRegex(BillingError, "денежные пределы"):
            self.fixed(D("6000000000000.00"), vat=D(100))


class DatabaseMoneyBoundaries(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(sandbox())

    def setUp(self):
        self.enterContext(patch.dict(registry._modules))
        self.enterContext(patch("billing.cbr.urlopen", side_effect=AssertionError("Сеть запрещена")))
        self.rules = profiles(db.ROOT / "profiles.demo.json")
        self.value = result_for(D("6000000000000.00"))
        register_calculator(lambda ctx, params: self.value)
        for code in ("A1", "B2"):
            self.rules[code].rules["ALL"].calculator = "boundary_test"

    def test_independent_clients_aggregate_may_exceed_single_numeric_limit(self):
        calculated = engine.run(self.dsn, self.rules, request("A1", "B2", vat_percent=0), demo=True)
        self.assertEqual([bill["net"] for bill in calculated["bills"]], [D("6000000000000.00")] * 2)
        self.assertEqual(calculated["total"], D("12000000000000.00"))

    def test_invalid_module_cannot_publish_snapshot_or_save_draft(self):
        # Даже если сторонний модуль обошёл создание/валидацию модели.
        unsafe_part = Part.model_construct(label="Учебная плата", qty=1, price=D(1),
                                           amount=MAX_MONEY + D("0.01"))
        self.value = Result.model_construct(units=1, explanation="Учебный расчёт", parts=[unsafe_part],
                                            amount=MAX_MONEY + D("0.01"))
        snapshots = Snapshots()
        app = create_app(self.dsn, self.rules, True, snapshots=snapshots)
        req = request("A1", vat_percent=0)
        with TestClient(app, base_url="http://localhost") as client:
            response = client.post("/api/calculate", json=req.model_dump(mode="json"))
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("snapshot", response.json())
        self.assertEqual(snapshots.used_bytes, 0)
        with patch.object(db, "save") as save, self.assertRaises(BillingError):
            engine.run(self.dsn, self.rules, req, demo=True, persist=True)
        save.assert_not_called()
