"""Benchmark of the demo billing entry point, not a production load test.

Run the same script from the roots of the baseline and changed checkouts:
    python -m tests.benchmark_batch out/batch-after.json
To execute this script against another checkout, set PYTHONPATH to that
checkout and run this file by absolute path. It always creates its own local
PostgreSQL sandbox; no DSN is taken from the environment or arguments.
"""
from argparse import ArgumentParser
from contextlib import closing
from datetime import date
from decimal import Decimal
from hashlib import sha256
import gc
import json
from pathlib import Path
from statistics import median
from time import perf_counter
import multiprocessing as mp
import sys
import tracemalloc
from unittest.mock import patch

import psycopg2
try:
    import psutil  # optional, only for sampled process RSS
except ImportError:
    psutil = None
from psycopg2.extras import execute_values

from billing import repository as db
from billing.demo import ROOT, sandbox
from billing.engine import run
from billing.models import Request, profiles


SIZES = (1, 10, 50, 100)
TYPES = ("A1", "B2", "C3", "D4")


def canonical(value):
    """Sorted mappings, original sequence order, exact decimal/date encodings."""
    def encode(v):
        if isinstance(v, Decimal):
            return {"decimal": str(v)}
        if isinstance(v, date):
            return {"date": v.isoformat()}
        raise TypeError(type(v).__name__)
    return json.dumps(value, default=encode, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


def fingerprint(result):
    return sha256(canonical(result)).hexdigest()


def synthetic_profiles():
    rules = profiles(ROOT / "profiles.demo.json")
    for n in range(1, max(SIZES) + 1):
        kind = TYPES[(n - 1) % len(TYPES)]
        code = f"BENCH{n:03}"
        rules[code] = rules[kind].model_copy(deep=True, update={
            "contract": "Synthetic benchmark", "double_signature": False,
            "payer_aliases": [f"Synthetic alias {n:03}"],
        })
    return rules


def prepare(dsn, groups):
    """Copy the demo tariff definitions; generate independent synthetic facts."""
    rules = synthetic_profiles()
    codes, expected, traffic = [], {}, []
    with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
        for n in range(1, max(SIZES) + 1):
            kind = TYPES[(n - 1) % len(TYPES)]
            code = f"BENCH{n:03}"
            alias = f"Synthetic alias {n:03}"
            codes.append(code)
            # Inherited tariff definition, no cloned client SQL/report files.
            cur.execute('INSERT INTO billing."Client" (code,name) VALUES (%s,%s) RETURNING id',
                        (code, code))
            client_id = cur.fetchone()[0]
            cur.execute('''INSERT INTO billing."ClientService" (client_id,code,name,active,valid_from,valid_to)
                           SELECT %s,s.code,s.name,s.active,s.valid_from,s.valid_to
                           FROM billing."ClientService" s JOIN billing."Client" c ON c.id=s.client_id
                           WHERE c.code=%s ORDER BY s.id''', (client_id, kind))
            cur.execute('''INSERT INTO billing."FixedTariff" (client_service_id,amount,valid_from,valid_to)
                           SELECT dst.id,f.amount,f.valid_from,f.valid_to
                           FROM billing."FixedTariff" f JOIN billing."ClientService" src ON src.id=f.client_service_id
                           JOIN billing."Client" c ON c.id=src.client_id
                           JOIN billing."ClientService" dst ON dst.client_id=%s AND dst.code=src.code
                           WHERE c.code=%s ORDER BY f.id''', (client_id, kind))
            cur.execute('''INSERT INTO billing."TieredTariff" (client_service_id,measurement_type,unit_size,minimum_amount,valid_from,valid_to)
                           SELECT dst.id,t.measurement_type,t.unit_size,t.minimum_amount,t.valid_from,t.valid_to
                           FROM billing."TieredTariff" t JOIN billing."ClientService" src ON src.id=t.client_service_id
                           JOIN billing."Client" c ON c.id=src.client_id
                           JOIN billing."ClientService" dst ON dst.client_id=%s AND dst.code=src.code
                           WHERE c.code=%s ORDER BY t.id''', (client_id, kind))
            cur.execute('''INSERT INTO billing."TariffZone" (tiered_tariff_id,from_units,to_units,unit_price)
                           SELECT dt.id,z.from_units,z.to_units,z.unit_price
                           FROM billing."TariffZone" z JOIN billing."TieredTariff" st ON st.id=z.tiered_tariff_id
                           JOIN billing."ClientService" src ON src.id=st.client_service_id
                           JOIN billing."Client" c ON c.id=src.client_id
                           JOIN billing."ClientService" dst ON dst.client_id=%s AND dst.code=src.code
                           JOIN billing."TieredTariff" dt ON dt.client_service_id=dst.id
                           WHERE c.code=%s ORDER BY z.id''', (client_id, kind))

            rows = {}
            for i in range(groups):
                day = date(2026, 6, 1 + i % 30)
                smi = ("MVT", "BSM", "BTM")[i % 3]
                gateway = None
                symbols = 0
                if kind == "C3" and i % 5 == 0:
                    gateway = ("DEMO001", "DEMO002")[(i // 5) % 2]
                    symbols = 1000 + n * 31 + i
                label = (code, f"Synthetic ({code})", f" {alias} ")[i % 3]
                # Shared group dimensions (same across payers), except sender;
                # unique eligible amounts allow independent per-payer checking.
                origin = f"SYN{i:05}"
                sender = code
                paid, written = n * 11 + i + 1, n * 7 + i + 1
                row = (day, label, smi, gateway, paid, written, symbols,
                       sender, origin, "DST", "SYNDEST", "QU")
                # Two physical rows aggregate into exactly one displayed group.
                traffic.extend((row, row))
                rows[origin] = dict(day=day, smi=smi, gateway=gateway, sender=sender,
                                    recipient="DST", destination="SYNDEST", priority="QU",
                                    has_symbols=symbols > 0, source_rows=2, paid=paid*2,
                                    written=written*2, symbols=symbols*2)
            # Out-of-period and paid=0 rows do not belong to eligible detail.
            # These still test independent source/preflight reconciliation.
            traffic.extend((date(2026, 5, 31), code, "MVT", None, 1, 1, 0,
                            code, "OUTSIDE", "DST", "SYNDEST", "QU") for _ in range(2))
            traffic.append((date(2026, 6, 15), code, "MVT", None, 0, n, 0,
                            code, "EXCLUDED", "DST", "SYNDEST", "QU"))
            expected[code] = rows
        execute_values(cur, '''INSERT INTO billing.stat_enriched
            (received_date,payer_resolved,smi,sita_gateway_address,paid_count_resolved,
             written_off_count,paid_symbols_count,from_client_id,from_sita_origin,
             to_client_id,to_sita_address,priority) VALUES %s''', traffic, page_size=1000)
        cur.execute('ANALYZE billing.stat_enriched')
    return rules, codes, expected


def verify(result, selected, expected):
    """Independent exact per-group fact oracle and result order check."""
    assert [bill["client"]["code"] for bill in result["bills"]] == selected
    for bill in result["bills"]:
        code = bill["client"]["code"]
        actual = bill["traffic"]
        check = expected[code]
        assert len(actual) == len(check), (code, "group count")
        assert {row["origin"] for row in actual} == set(check), (code, "origins")
        for row in actual:
            oracle = check[row["origin"]]
            assert all(row[k] == v for k, v in oracle.items()), (code, row["origin"])
            assert row["included"], (code, "expected included")
        diag = result["payer_diagnostics"]["selected_by_code"][code]
        assert diag["eligible_rows"] == sum(row["source_rows"] for row in check.values())
        assert diag["rows"] == diag["eligible_rows"] + 1  # paid=0 excluded fixture
        for key in ("paid", "written", "symbols"):
            assert diag["eligible_" + key] == sum(row[key] for row in check.values())
        assert bill["net"] == sum(s["amount"] for s in bill["services"])
        assert bill["net"] == sum(line["amount"] for line in bill["lines"])
    for key in ("net", "vat", "total"):
        assert result[key] == sum(bill[key] for bill in result["bills"])


def one(dsn, rules, selected, *, memory=False):
    req = Request(start="2026-06-01", end="2026-06-30", clients=selected,
                  usd_rate="90", vat_percent="20")
    queries = 0
    original = db._Cursor.execute

    def counted(self, query, vars=None):
        nonlocal queries
        queries += 1
        return original(self, query, vars)

    gc.collect()
    if memory:
        tracemalloc.start()
    try:
        with patch.object(db._Cursor, "execute", counted):
            start = perf_counter()
            result = run(dsn, rules, req, demo=True)
            elapsed = perf_counter() - start
        peak = tracemalloc.get_traced_memory()[1] if memory else None
    finally:
        if memory:
            tracemalloc.stop()
    return result, queries, elapsed, peak


def rss_worker(dsn, selected, response):
    """Spawned child uses only the parent sandbox connection string via IPC."""
    try:
        req = Request(start="2026-06-01", end="2026-06-30", clients=selected,
                      usd_rate="90", vat_percent="20")
        rules = synthetic_profiles()
        base = psutil.Process().memory_info().rss if psutil is not None else None
        result = run(dsn, rules, req, demo=True)
        peak = None
        try:
            import resource
            # Unix ru_maxrss: KiB on Linux, bytes on macOS.
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            if sys.platform != "darwin":
                peak *= 1024
        except ImportError:
            if psutil is not None:
                peak = getattr(psutil.Process().memory_info(), "peak_wset", None)
        signature = fingerprint(result)
        # Record memory high-water before fingerprint serialization, not after it.
        response.send((base, peak, signature))
    finally:
        response.close()


def rss_run(dsn, selected, signature):
    """Separate fresh child: process memory high-water, not allocator reuse."""
    ctx = mp.get_context("spawn")
    receive, send = ctx.Pipe(duplex=False)
    worker = ctx.Process(target=rss_worker, args=(dsn, selected, send))
    worker.start()
    send.close()
    sampled = []
    process = psutil.Process(worker.pid) if psutil is not None else None
    try:
        while worker.is_alive():
            if process is not None:
                try:
                    sampled.append(process.memory_info().rss)
                except psutil.Error:
                    pass
            worker.join(0.005)
        worker.join()
        if worker.exitcode != 0 or not receive.poll():
            raise RuntimeError("RSS measurement worker failed")
        base, native_peak, actual = receive.recv()
        assert actual == signature
    finally:
        receive.close()
        if worker.is_alive():
            worker.terminate()
            worker.join()
    # Native high water includes process startup/imports and on some systems
    # pre-exec inherited footprint; do not treat it as calculation-only.
    # Fallback sampled RSS may include hashing and miss short-lived spikes.
    return base, native_peak if native_peak is not None else max(sampled, default=None)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--groups", type=int, default=120)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.groups < 100 or args.repeats < 3:
        parser.error("Require at least 100 groups/client and 3 measured runs")
    records = []
    with sandbox() as dsn:
        rules, codes, expected = prepare(dsn, args.groups)
        for count in SIZES:
            # Nontrivial input order tests request-order stability.
            selected = list(reversed(codes[:count]))
            warm, _, _, _ = one(dsn, rules, selected)
            verify(warm, selected, expected)
            signature = fingerprint(warm)
            del warm
            times, query_counts = [], []
            for _ in range(args.repeats):
                result, queries, elapsed, _ = one(dsn, rules, selected)
                verify(result, selected, expected)
                assert fingerprint(result) == signature
                times.append(elapsed)
                query_counts.append(queries)
                del result
            rss_base, rss_peak = rss_run(dsn, selected, signature)
            # Separate allocation-traced run: do not distort wall-time results.
            result, mem_queries, _, peak = one(dsn, rules, selected, memory=True)
            verify(result, selected, expected)
            assert fingerprint(result) == signature
            assert len(set(query_counts + [mem_queries])) == 1
            record = {
                "clients": count,
                "groups": sum(len(b["traffic"]) for b in result["bills"]),
                "source_rows": sum(row["source_rows"] for b in result["bills"] for row in b["traffic"]),
                "execute_calls": query_counts[0],
                "repeats": args.repeats,
                "median_ms": round(median(times) * 1000, 3),
                "wall_ms": [round(x * 1000, 3) for x in times],
                "peak_python_bytes": peak,
                "rss_baseline_bytes": rss_base,
                "rss_peak_bytes": rss_peak,
                "totals": {key: str(result[key]) for key in ("net", "vat", "total")},
                "fingerprint": signature,
            }
            records.append(record)
            print(json.dumps(record, ensure_ascii=False), flush=True)
            del result
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({
        "groups_per_client": args.groups,
        "memory_method": "tracemalloc peak Python allocations, excludes native/libpq and PostgreSQL memory; fresh spawned untraced worker per size, Unix ru_maxrss or Windows peak_wset (includes imports, excludes PostgreSQL); optional psutil sampling ~5 ms fallback may include hashing and miss brief spikes",
        "timing_method": "perf_counter median of warmed untraced repeat runs; includes connection and billing run, not fixture setup or hashing",
        "results": records,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
