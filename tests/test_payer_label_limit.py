"""Distinct payer-label guard rejects overflow before partial reconciliation."""
from datetime import date
from unittest import TestCase
from unittest.mock import patch
from billing import repository as db
from billing.demo import sandbox
from billing.pricing import BillingError


class PayerLabelLimit(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(sandbox())

    def test_limit_counts_raw_labels_not_detail_groups_and_never_truncates(self):
        day = date(2026, 9, 1)
        with db.transaction(self.dsn, write=True) as cur:
            cur.executemany('''INSERT INTO billing.stat_enriched
                (received_date,payer_resolved,smi,paid_count_resolved,written_off_count,paid_symbols_count)
                VALUES (%s,%s,'MVT',1,1,0)''', [(day,f'Synthetic {i} (A1)') for i in range(3)])
        with db.transaction(self.dsn) as cur, patch.object(db,'MAX_PAYER_LABELS',3):
            scope = db.validate_payers(cur,day,day,selected=['A1'])
            self.assertEqual(len(scope.labels['A1']),3)
            rows = db.load_traffic_batch(cur,['A1'],day,day,scope=scope)['A1']
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0]['source_rows'],3)
        with db.transaction(self.dsn) as cur, patch.object(db,'MAX_PAYER_LABELS',2), \
                patch.object(db,'resolve_payers') as resolve:
            with self.assertRaisesRegex(BillingError,'Слишком много различных меток'):
                db.validate_payers(cur,day,day,selected=['A1'])
            resolve.assert_not_called()
