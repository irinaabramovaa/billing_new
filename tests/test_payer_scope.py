"""Synthetic unit and disposable-PostgreSQL tests for payer resolution F03."""
from datetime import date
from unittest import TestCase

from billing import repository as db
from billing.demo import sandbox
from billing.models import Profile
from billing.payers import (classify, check_aliases, payer_aliases, reconcile_details,
                            resolve_payers, zero, add)
from billing.pricing import BillingError

START, END = date(2026, 6, 1), date(2026, 6, 30)
KNOWN = {"A1": True, "B2": True, "X9": False}


def row(label, **values):
    return dict(payer_label=label, grand_total=0, **(zero() | values))


def with_total(rows):
    total = zero()
    for r in rows:
        add(total, r)
    return rows + [dict(payer_label=None, grand_total=1, **total)]


def profile(*aliases):
    return Profile(rules={"ALL": {"kind": "messages"}}, payer_aliases=list(aliases))


class PayerResolverTests(TestCase):
    def test_exact_canonical_and_alias(self):
        aliases = payer_aliases({"A1": profile("Legacy авиакомпания A1")})
        for label in ("A1", " A1 ", "Airline (A1)", "Legacy авиакомпания A1"):
            self.assertEqual(classify(label, KNOWN, aliases, {"A1"}), ("selected", "A1"))
        self.assertEqual(classify("A1 airline (B2)", KNOWN, aliases, {"A1"}), ("nonselected", "B2"))
        self.assertEqual(classify("X9", KNOWN, aliases, {"A1"}), ("inactive", "X9"))
        self.assertEqual(classify(" Другой трафик ", KNOWN, aliases, {"A1"}), ("other_traffic", None))

    def test_no_arbitrary_code_search(self):
        for label in ("A1 legacy", "Aviacompany A1", "A1 (B2) trailing", "a1", "Code (A1 )", "A1X", "A1' OR true --"):
            self.assertEqual(classify(label, KNOWN, {}, {"A1"}), ("unmatched", None))
        self.assertEqual(classify("Carrier (A10)", KNOWN, {}, {"A1"}), ("unknown_code", None))
        for label in (None, "", "  "):
            self.assertEqual(classify(label, KNOWN, {}, {"A1"}), ("missing_payer", None))

    def test_alias_collision_fail_closed_even_before_observed(self):
        with self.assertRaises(BillingError):
            payer_aliases({"A1": profile("legacy"), "B2": profile(" legacy ")})
        for aliases in ({"B2": "A1"}, {"Carrier (B2)": "A1"}, {"Carrier (A10)": "A1"},
                        {"Другой трафик": "A1"}, {"legacy": "A10"}):
            with self.subTest(aliases=aliases), self.assertRaises(BillingError):
                check_aliases(KNOWN, aliases)
        self.assertEqual(classify("Carrier (B2)", KNOWN, {"Carrier (B2)": "A1"}, {"A1"}),
                         ("ambiguous", None))

    def test_reconciliation_and_exact_raw_labels(self):
        rs = [row(" A1 ", rows=2, paid=3, written=3, eligible_rows=1, eligible_paid=3, eligible_written=3,
                  null_symbols=1), row("Carrier (B2)", rows=1, paid=5), row("External (X9)", rows=1, paid=7),
              row("Другой трафик", rows=1, paid=9)]
        scope = resolve_payers(with_total(rs), KNOWN, ["A1"], {}, START, END)
        self.assertEqual(scope.labels, {"A1": (" A1 ",)})
        self.assertEqual(scope.diagnostics["source"]["rows"], 5)
        self.assertEqual(scope.diagnostics["statuses"]["inactive"]["paid"], 7)
        self.assertEqual(scope.diagnostics["statuses"]["nonselected"]["paid"], 5)
        self.assertEqual(scope.diagnostics["statuses"]["other_traffic"]["paid"], 9)
        self.assertEqual(scope.diagnostics["source"]["null_symbols"], 1)
        self.assertNotIn(" A1 ", str(scope.diagnostics))
        reconcile_details("A1", [dict(source_rows=1, paid=3, written=3, symbols=0)], scope)
        with self.assertRaisesRegex(BillingError, "не совпадает"):
            reconcile_details("A1", [dict(source_rows=1, paid=3, written=4, symbols=0)], scope)
        bad_total = with_total(rs)
        bad_total[-1]["paid"] += 1
        with self.assertRaisesRegex(BillingError, "не совпадает"):
            resolve_payers(bad_total, KNOWN, ["A1"], {}, START, END)

    def test_unresolved_error_sanitized_and_aggregated(self):
        rs = [row(None, rows=2, paid=10, written=12, symbols=5, null_symbols=1),
              row("Private label A1", rows=1, paid=4), row("Airline (A10)", rows=1, paid=7)]
        with self.assertRaises(BillingError) as err:
            resolve_payers(with_total(rs), KNOWN, ["A1"], {}, START, END)
        message = str(err.exception)
        self.assertIn("пустой/NULL", message)
        self.assertIn("неизвестный код", message)
        self.assertIn("нет точного соответствия", message)
        self.assertIn("строк 2, отправлено 10, списано 12, символов 5", message)
        self.assertNotIn("Private label", message)


class PostgreSQLPayers(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(sandbox())

    def insert(self, day, records):
        with db.transaction(self.dsn, write=True) as cur:
            cur.executemany('''INSERT INTO billing.stat_enriched
                (received_date,payer_resolved,smi,paid_count_resolved,written_off_count,paid_symbols_count)
                VALUES (%s,%s,'MVT',%s,%s,%s)''', [(day,*r) for r in records])

    def test_demo_period_ledger_and_separate_payers(self):
        with db.transaction(self.dsn) as cur:
            scope = db.validate_payers(cur, START, END, selected=["A1", "B2"])
            self.assertEqual(scope.diagnostics["source"]["rows"], 22)
            self.assertEqual(scope.diagnostics["statuses"]["inactive"]["rows"], 2)
            self.assertEqual(scope.diagnostics["statuses"]["other_traffic"]["rows"], 1)
            self.assertEqual(scope.diagnostics["statuses"]["selected"]["rows"], 8)
            for code in ("A1", "B2"):
                rows = db.load_traffic(cur, code, START, END, scope=scope)
                self.assertEqual(len(rows), 3)
                self.assertEqual(sum(r["written"] for r in rows), 143000)
                self.assertEqual(sum(r["source_rows"] for r in rows), 3)
            self.assertEqual(db.load_traffic(cur, "A1' OR true --", START, END), [])

    def test_sql_exact_alias_separate_from_canonical(self):
        d = date(2026, 10, 4)
        self.insert(d, [(" A1 ", 2, 2, 0), ("Legacy A1",3,3,0),
                        ("A1 airline (B2)",5,5,0), ("X9",7,7,0), ("Другой трафик",11,11,0)])
        aliases = {"Legacy A1": "A1"}
        with db.transaction(self.dsn) as cur:
            scope = db.validate_payers(cur,d,d,selected=["A1","B2"],aliases=aliases)
            self.assertEqual(sum(r["written"] for r in db.load_traffic(cur,"A1",d,d,scope=scope)),5)
            self.assertEqual(sum(r["written"] for r in db.load_traffic(cur,"B2",d,d,scope=scope)),5)
            self.assertEqual(scope.diagnostics["statuses"]["inactive"]["written"],7)
            self.assertEqual(scope.diagnostics["statuses"]["other_traffic"]["written"],11)
            self.assertEqual(scope.diagnostics["source"]["written"],28)
        with db.transaction(self.dsn) as cur, self.assertRaisesRegex(BillingError,"нет точного соответствия"):
            db.validate_payers(cur,d,d,selected=["A1","B2"])

    def test_sql_rejects_unknown_and_missing(self):
        d = date(2026, 11, 4)
        self.insert(d, [(None,2,2,0),("A10 carrier",3,3,0),("Carrier (A10)",4,4,0)])
        with db.transaction(self.dsn) as cur, self.assertRaises(BillingError) as err:
            db.validate_payers(cur,d,d,selected=["A1"])
        message = str(err.exception)
        self.assertIn("пустой/NULL", message)
        self.assertIn("нет точного соответствия", message)
        self.assertIn("неизвестный код", message)

    def test_sql_null_measure_diagnostics_keep_existing_policy(self):
        d = date(2026, 12, 4)
        self.insert(d, [("A1",None,None,100), ("A1",3,None,None),("A1",0,123,0)])
        with db.transaction(self.dsn) as cur:
            scope = db.validate_payers(cur,d,d,selected=["A1"])
            total = scope.diagnostics["source"]
            self.assertEqual((total["null_paid"],total["null_written"],total["null_symbols"]),(1,2,1))
            self.assertEqual((total["rows"],total["eligible_rows"],total["written"],total["eligible_written"]),(3,2,123,0))
            traffic = db.load_traffic(cur,"A1",d,d,scope=scope)
            self.assertEqual(sum(r["source_rows"] for r in traffic),2)
            self.assertEqual(sum(r["symbols"] for r in traffic),100)
            self.assertEqual(sum(r["paid"] for r in traffic),3)
            with self.assertRaisesRegex(BillingError,"не относится"):
                db.load_traffic(cur,"A1",START,END,scope=scope)
