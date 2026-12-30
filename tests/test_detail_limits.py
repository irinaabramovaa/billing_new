"""Fail closed at the detail row budget, on disposable demo PostgreSQL."""
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from billing import repository as db
from billing.demo import ROOT, sandbox
from billing.engine import run
from billing.models import profiles
from billing.pricing import BillingError
from tests.test_calculation import request


class DetailLimits(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(sandbox())
        cls.rules = profiles(ROOT / "profiles.demo.json")

    def test_batch_boundary_is_inclusive_and_never_truncates(self):
        with patch.object(db, "MAX_DETAIL_ROWS", 3):
            one = run(self.dsn, self.rules, request("A1"), demo=True)
            self.assertEqual(len(one["bills"][0]["traffic"]), 3)
            self.assertEqual(one["total"], Decimal("16644"))
            with self.assertRaisesRegex(BillingError, "Слишком много строк детализации"):
                run(self.dsn, self.rules, request("A1", "B2"), demo=True)

    def test_extra_shares_remaining_budget_with_all_selected_clients(self):
        with patch.object(db, "MAX_DETAIL_ROWS", 11):
            result = run(self.dsn, self.rules, request("C3", "A1"), demo=True)
            self.assertEqual(sum(len(b["traffic"]) for b in result["bills"]), 9)
            self.assertEqual(len(result["bills"][0]["extra"]["rows"]), 2)
            self.assertEqual(result["total"], Decimal("83454"))
        with patch.object(db, "MAX_DETAIL_ROWS", 10):
            with self.assertRaisesRegex(BillingError, "C3.*Слишком много строк детализации"):
                run(self.dsn, self.rules, request("C3", "A1"), demo=True)

    def test_extra_empty_at_zero_budget_preserves_columns(self):
        req = request("C3", start="2026-08-01", end="2026-08-31")
        with db.transaction(self.dsn) as cur:
            result = db.load_extra(cur, "C3", req.start, req.end, demo=True, max_rows=0)
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["headers"], ["Дата UTC", "Двойная подпись", "Тип", "Отправлено", "Списано"])
