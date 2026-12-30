from datetime import date
from decimal import Decimal as D
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

from pydantic import ValidationError

from billing import repository as db
from billing.cbr import usd_on
from billing.demo import sandbox
from billing.engine import run
from billing.models import Request, profiles
from billing.pricing import price, BillingError


def request(*clients, **values):
    return Request(**dict(dict(start="2026-06-01", end="2026-06-30", clients=list(clients),
                               usd_rate="90", vat_percent="20"), **values))


class Pricing(TestCase):
    def setUp(self):
        self.s = dict(fixed_id=None, minimum_amount=None, unit_size=1000, zones=[
            dict(from_units=1, to_units=100, unit_price=D(100)),
            dict(from_units=101, to_units=None, unit_price=D(90))])

    def test_rounding_and_threshold(self):
        for v, n, expected in [(0,0,0),(1,1,100),(1000,1,100),(100000,100,10000),
                               (100001,101,10090),(143000,143,13870)]:
            units, parts, net = price(self.s, v, D(1))
            self.assertEqual((units,net),(n,expected))
            self.assertEqual(net, sum(p["amount"] for p in parts))

    def test_floor(self):
        self.s["minimum_amount"] = D("15000")
        _, items, net = price(self.s, 143000, D(1))
        self.assertEqual((net,items[-1]["amount"]),(15000,1130))

    def test_currency_half_up(self):
        self.assertEqual(price(dict(fixed_id=1, amount=D("2.50")), None, D("90.002"))[2], D("225.01"))

    def test_bad_zones(self):
        for lo in (100,102):
            self.s["zones"][1]["from_units"] = lo
            with self.assertRaises(BillingError):
                price(self.s,101000,D(1))
        self.s["zones"].pop()
        with self.assertRaises(BillingError):
            price(self.s,101000,D(1))

    def test_period_and_inputs(self):
        for kw in [dict(end="2026-07-01"),dict(end="2026-05-01"),dict(usd_rate=0),
                   dict(vat_percent=-1),dict(vat_percent="1.555")]:
            with self.assertRaises(ValidationError):
                request("C3", **kw)
        with self.assertRaises(ValidationError):
            request("A1","A1")

    def test_cbr_nominal_and_weekend(self):
        data = b'<ValCurs Date="28.06.2025"><Valute><CharCode>USD</CharCode><Nominal>10</Nominal><Value>784,685</Value></Valute></ValCurs>'
        with patch("billing.cbr.urlopen", return_value=BytesIO(data)) as get:
            rate = usd_on(date(2025,6,30))
            self.assertIn("date_req=30/06/2025",get.call_args.args[0])
            self.assertEqual(rate["rate"],"78.4685")
            self.assertEqual(rate["published"],date(2025,6,28))

    def test_cbr_failure(self):
        with patch("billing.cbr.urlopen", side_effect=TimeoutError), self.assertRaises(BillingError):
            usd_on(date(2025,6,30))


class PostgreSQL(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(sandbox())

    def setUp(self):
        self.p = profiles(db.ROOT/"profiles.demo.json")

    def bill(self, *codes, **kw):
        return run(self.dsn,self.p,request(*codes,**kw),demo=True)["bills"][0]

    def assert_totals(self, result, totals, clients):
        def amounts(record):
            values = tuple(record[key] for key in ("net", "vat", "total"))
            for value in values:
                self.assertIsInstance(value, D)
            return values

        self.assertEqual(amounts(result), totals)
        self.assertCountEqual([b["client"]["code"] for b in result["bills"]], clients)
        for bill in result["bills"]:
            code = bill["client"]["code"]
            with self.subTest(client=code):
                self.assertEqual(amounts(bill), clients[code])
                self.assertEqual(sum(line["amount"] for line in bill["lines"]), clients[code][0])

    def test_june_client_and_run_totals(self):
        result = run(self.dsn, self.p, request("A1", "B2", "C3", "D4"), demo=True)
        self.assert_totals(result, (96945, 19389, 116334), {
            "A1": (13870, 2774, 16644),
            "B2": (13870, 2774, 16644),
            "C3": (55675, 11135, 66810),
            "D4": (13530, 2706, 16236),
        })

    def test_partial_june_rounds_packages_and_prorates_fixed_fee(self):
        req = request("A1", "D4", start="2026-06-07", end="2026-06-17")
        result = run(self.dsn, self.p, req, demo=True)
        self.assert_totals(result, (D("5403.33"), D("1080.67"), D("6484.00")), {
            "A1": (3100, 620, 3720),
            "D4": (D("2303.33"), D("460.67"), D("2764.00")),
        })
        # Единственный день с трафиком за этот интервал — 15 июня, 30 500 BSM.
        services = {(b["client"]["code"], s["code"]): (s["volume"], s["units"], s["amount"])
                    for b in result["bills"] for s in b["services"]}
        self.assertEqual(services, {
            ("A1", "ALL"): (30500, 31, 3100),
            ("D4", "VVL"): (0, 0, 0),
            ("D4", "BAG"): (30500, 31, 2010),
            ("D4", "MONTH"): (None, 1, D("293.33")),
        })

    def test_august_preserves_fixed_services_and_minimum(self):
        req = request("A1", "B2", "C3", "D4", start="2026-08-01", end="2026-08-31")
        result = run(self.dsn, self.p, req, demo=True)
        self.assert_totals(result, (8950, 1790, 10740), {
            "A1": (0, 0, 0),
            "B2": (0, 0, 0),
            "C3": (7650, 1530, 9180),
            "D4": (1300, 260, 1560),
        })
        for bill in result["bills"]:
            self.assertEqual(bill["traffic"], [])
            for service in bill["services"]:
                if service["volume"] is not None:
                    minimum = 500 if (bill["client"]["code"], service["code"]) == ("D4", "BAG") else 0
                    self.assertEqual((service["volume"], service["units"], service["amount"]), (0, 0, minimum))

    def test_separate_client_filters_and_dates(self):
        bill = self.bill("A1", usd_rate=None)
        self.assertEqual(len(bill["traffic"]),3)
        self.assertEqual(bill["services"][0]["volume"],143000)
        self.assertEqual(bill["vat"],2774)
        self.assertEqual(bill["total"],16644)
        self.assertEqual(self.bill("A1",start="2026-06-30")["services"][0]["volume"],12500)

    def test_same_price_different_lines(self):
        a,b = run(self.dsn,self.p,request("A1","B2"))["bills"]
        self.assertEqual([x["amount"] for x in a["lines"]],[13870])
        self.assertEqual([x["amount"] for x in b["lines"]],[10000,3870])
        self.assertEqual(a["total"],b["total"])

    def test_mvl_separate_rounding_and_zero_paid(self):
        b = self.bill("C3")
        s = {i["code"]:i for i in b["services"]}
        self.assertEqual([s[k]["volume"] for k in ("VVL","BSM","BTM")],[100000,30500,12500])
        self.assertEqual([s[k]["volume"] for k in ("MVL1","MVL2")],[1000001,499000])
        self.assertEqual([s[k]["units"] for k in ("MVL1","MVL2")],[2,1])
        self.assertEqual([s[k]["amount"] for k in ("MVL1","MVL2")],[21600,13500])
        self.assertEqual([s[k]["amount"] for k in ("ACCESS","ADDR1","ADDR2")],[4500,1350,1800])
        messages = 100 * 100 + 31 * 65 + 13 * 70
        international = (50 + 15 + 20 + 2 * 120 + 150) * 90
        self.assertEqual(b["net"],messages + international)
        self.assertEqual(self.bill("C3",usd_rate=91)["net"]-b["net"],475)

    def test_baggage_together(self):
        b = self.bill("D4")
        self.assertEqual([s["volume"] for s in b["services"]],[100000,43000,None])
        self.assertEqual(b["net"],13530)

    def test_no_traffic(self):
        b = self.bill("C3",start="2026-08-01",end="2026-08-31")
        self.assertEqual(b["traffic"],[])
        self.assertEqual(b["net"],7650)

    def test_missing_rate(self):
        # Browser/demo now requests the official end-date rate automatically.
        # A provider failure must still fail closed rather than use a fallback.
        with patch("billing.engine.usd_on",side_effect=BillingError("synthetic provider failure")) as quote:
            with self.assertRaisesRegex(BillingError,"официальный курс USD"):
                self.bill("C3",usd_rate=None)
        quote.assert_called_once_with(date(2026,6,30))

    def test_duplicate_access(self):
        self.p["C3"].rules["ADDR1"] = self.p["C3"].rules["ACCESS"]
        with self.assertRaisesRegex(BillingError,"Повторная"):
            self.bill("C3")

    def test_missing_address(self):
        self.p["C3"].rules["MVL1"].gateway = "MISSING"
        with self.assertRaisesRegex(BillingError,"DEMO001"):
            self.bill("C3")

    def test_missing_access(self):
        self.p["C3"].rules["ACCESS"].kind = "fixed"
        with self.assertRaisesRegex(BillingError,"MQ"):
            self.bill("C3")

    def test_missing_rent(self):
        self.p["C3"].rules["ADDR2"].kind = "fixed"
        with self.assertRaisesRegex(BillingError,"DEMO002"):
            self.bill("C3")

    def test_tariff_conflict_stops_run(self):
        with db.transaction(self.dsn,write=True) as cur:
            cur.execute('''INSERT INTO billing."FixedTariff"(client_service_id,amount,valid_from,valid_to)
                           VALUES (1,100,'2026-09-10','2026-09-20')''')
        with self.assertRaisesRegex(BillingError,"один тариф"):
            self.bill("A1",start="2026-09-01",end="2026-09-30")

    def test_explicit_alias_and_parenthesized_payers(self):
        with db.transaction(self.dsn,write=True) as cur:
            cur.execute("""INSERT INTO billing.stat_enriched VALUES
                       ('2026-10-10','Авиакомпания A1','MVT',NULL,2,2,0),
                       ('2026-10-10','A1 авиакомпания (B2)','MVT',NULL,3,3,0)""")
        with self.assertRaisesRegex(BillingError,"нет точного соответствия"):
            self.bill("A1",start="2026-10-01",end="2026-10-31")
        self.p["A1"].payer_aliases.append("Авиакомпания A1")
        for code, count in (("A1",2),("B2",3)):
            b=self.bill(code,start="2026-10-01",end="2026-10-31")
            self.assertEqual(b["services"][0]["volume"],count)
        with db.transaction(self.dsn,write=True) as cur:
            cur.execute("""INSERT INTO billing.stat_enriched VALUES
                       ('2026-10-11','A10','MVT',NULL,6,6,0)""")
        with self.assertRaisesRegex(BillingError,"нет точного соответствия"):
            self.bill("A1",start="2026-10-01",end="2026-10-31")

    def test_overlapping_groups(self):
        self.p["C3"].rules["BTM"].smi.append("BSM")
        with self.assertRaisesRegex(BillingError,"BSM"):
            self.bill("C3")

    def test_safely_bound_client(self):
        with db.transaction(self.dsn) as cur:
            cur.execute("SHOW transaction_read_only")
            self.assertEqual(cur.fetchone()["transaction_read_only"],"on")
            self.assertEqual(db.load_traffic(cur,"A1' OR true --",date(2026,6,1),date(2026,6,30)),[])

    def test_persistence(self):
        req = request("A1","C3")
        r = run(self.dsn,self.p,req,persist=True,demo=True)
        with self.assertRaises(BillingError):
            run(self.dsn,self.p,req,persist=True,demo=True)
        with db.transaction(self.dsn) as cur:
            cur.execute('SELECT count(*) AS n,sum(amount) AS net FROM billing."BillingResult" WHERE billing_run_id=%s',(r["run_id"],))
            self.assertEqual(dict(cur.fetchone()),dict(n=9,net=r["net"]))
