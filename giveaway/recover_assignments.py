#!/usr/bin/env python3
"""Rebuild giveaway_assignments rows lost by the old order sync, from what OMS ships.

Background: the order sync used to delete and re-insert an order's tkorders_items rows
on every refresh. giveaway_assignments references those rows ON DELETE CASCADE, so each
refresh wiped the order's giveaway books (locked ones too). The sync is fixed; this
script restores the books of packages that are already in OMS.

For every package (store + tracking) that has a lottery unit without a book and an OMS
outbound order (latest one that is not cancelled):
  1. read the package's products from the OMS detail API (fallback: productList stored
     in oms_outbound_orders.raw_json by Create package);
  2. take away the books of the other lines (seller SKUs, bundle books) and the giveaway
     books that are still assigned;
  3. what is left are the lost giveaway books: they go to the missing units in order
     (order time, order, line, unit) as LOCKED rows, assigned_by = 'recovered'.
Packages where the leftover count differs from the missing units are only reported.

Run from the baseline root. A time range is required (order creation date, US Eastern):
    python giveaway/recover_assignments.py --from 2026-11-21 --to 2026-12-07            # preview only
    python giveaway/recover_assignments.py --from 2026-11-21 --to 2026-12-07 --apply    # write the rows
    python giveaway/recover_assignments.py --days 7 --store VB
    python giveaway/recover_assignments.py --tracking 9200190394227208292333            # one package
"""
import argparse
import json
import os
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]   # baseline/
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

try:
    from dotenv import load_dotenv
    load_dotenv(BASE_DIR / '.env')
except ImportError:
    pass

from api.omsapi.client import OmsClient            # noqa: E402
from db import get_db                              # noqa: E402
from giveaway import service as gs                 # noqa: E402
from tk.tkorders.orders_search import _package_contents   # noqa: E402

STORES = {'TU': 1, 'VB': 2, '1': 1, '2': 2}
DETAIL_PATH = '/v1/outboundOrder/detail'
DETAIL_BATCH = 50
CANCELLED_STATUS = '4'
ET = ZoneInfo('America/New_York')
OMS_TZ = ZoneInfo('Asia/Shanghai')     # OMS returns its times in Beijing time


def rows(cur, sql, args=()):
    cur.execute(sql, list(args))
    return cur.fetchall()


def missing_units(cur, store_id=None, start=None, end=None, tracking=None):
    """{(store_id, TRACKING): [(store_id, order_id, line_item_id, unit_no), ...]} in order."""
    where, args = [gs.LOTTERY_LINE_SQL, gs.NOT_CANCELLED_SQL, "TRIM(i.tracking_number) <> ''"], []
    if store_id:
        where.append('o.store_id = %s')
        args.append(store_id)
    if start:
        where.append('o.create_time >= %s')
        args.append(start)
    if end:
        where.append('o.create_time < %s')
        args.append(end)
    if tracking:
        where.append('UPPER(TRIM(i.tracking_number)) = %s')
        args.append(tracking.strip().upper())
    lines = rows(cur, f"""
        SELECT i.store_id, i.order_id, i.line_item_id, TRIM(i.tracking_number) AS tracking,
               GREATEST(COALESCE(i.quantity, 1), 1) AS quantity
        FROM tkorders_items i JOIN tkorders o ON o.store_id=i.store_id AND o.order_id=i.order_id
        WHERE {' AND '.join(where)}
        ORDER BY o.create_time, o.order_id, i.id""", args)
    have = {}
    keys = [(l['store_id'], l['order_id'], l['line_item_id']) for l in lines]
    for i in range(0, len(keys), 300):
        chunk = keys[i:i + 300]
        for a in rows(cur, f"""SELECT store_id, order_id, line_item_id, unit_no FROM giveaway_assignments
                               WHERE (store_id, order_id, line_item_id) IN ({','.join(['(%s,%s,%s)'] * len(chunk))})""",
                      [v for k in chunk for v in k]):
            have.setdefault((a['store_id'], str(a['order_id']), str(a['line_item_id'])), set()).add(int(a['unit_no']))
    out = {}
    for l in lines:
        got = have.get((l['store_id'], str(l['order_id']), str(l['line_item_id'])), set())
        for u in range(1, int(l['quantity']) + 1):
            if u not in got:
                out.setdefault((l['store_id'], l['tracking'].upper()), []).append(
                    (l['store_id'], l['order_id'], l['line_item_id'], u))
    return out


def oms_orders(cur, trackings):
    """{TRACKING: latest not-cancelled oms_outbound_orders row}."""
    out = {}
    trackings = list(trackings)
    for i in range(0, len(trackings), 500):
        chunk = trackings[i:i + 500]
        for r in rows(cur, f"""SELECT oms_order_no, tracking_number, status, oms_create_time, source, raw_json
                               FROM oms_outbound_orders
                               WHERE tracking_number IN ({','.join(['%s'] * len(chunk))})
                                 AND COALESCE(status, '') <> %s
                               ORDER BY oms_create_time IS NULL, oms_create_time""", chunk + [CANCELLED_STATUS]):
            out[r['tracking_number'].upper()] = r          # later (newer) rows win
    return out


def products_from_json(raw):
    try:
        data = json.loads(raw or '{}')
    except ValueError:
        return None
    plist = data.get('productList') if isinstance(data, dict) else None
    if not plist:
        return None
    return Counter({str(p.get('sku') or '').strip(): int(p.get('quantity') or 0)
                    for p in plist if p.get('sku')})


def oms_products(client, oms_rows):
    """{oms_order_no: Counter(sku -> qty)} from the detail API, raw_json as fallback."""
    out = {}
    real = [r['oms_order_no'] for r in oms_rows if not str(r['oms_order_no']).startswith('PUSH:')]
    for i in range(0, len(real), DETAIL_BATCH):
        batch = real[i:i + DETAIL_BATCH]
        try:
            details = client._post(DETAIL_PATH, {'outboundOrderNoList': batch})
        except Exception as exc:
            print(f'  OMS detail call failed for {len(batch)} orders: {exc}', flush=True)
            continue
        for d in details if isinstance(details, list) else [details] if details else []:
            if isinstance(d, dict) and d.get('outboundOrderNo') and d.get('productList'):
                out[d['outboundOrderNo']] = Counter()
                for p in d['productList']:
                    if p.get('sku'):
                        out[d['outboundOrderNo']][str(p['sku']).strip()] += int(p.get('quantity') or 0)
    for r in oms_rows:
        if r['oms_order_no'] not in out:
            c = products_from_json(r['raw_json'])
            if c:
                out[r['oms_order_no']] = c
    return out


def main():
    ap = argparse.ArgumentParser(description='Restore lost giveaway books of packages already in OMS.')
    ap.add_argument('--apply', action='store_true', help='write the rows (default: preview)')
    ap.add_argument('--store', choices=list(STORES))
    ap.add_argument('--from', dest='date_from', type=date.fromisoformat, help='first order date (ET), YYYY-MM-DD')
    ap.add_argument('--to', dest='date_to', type=date.fromisoformat, help='last order date (ET), inclusive')
    ap.add_argument('--days', type=int, help='instead of --from/--to: the last N days')
    ap.add_argument('--tracking')
    a = ap.parse_args()
    if not (a.date_from or a.days or a.tracking):
        ap.error('give a time range: --from YYYY-MM-DD [--to YYYY-MM-DD], or --days N (or one --tracking)')
    utc = lambda d: datetime.combine(d, time.min, tzinfo=ET).astimezone(timezone.utc).replace(tzinfo=None)
    start = end = None
    if a.days:
        start = datetime.utcnow() - timedelta(days=a.days)
    if a.date_from:
        start = utc(a.date_from)
        end = utc((a.date_to or datetime.now(ET).date()) + timedelta(days=1))
    if start:
        print(f'Orders created {start:%Y-%m-%d %H:%M} -> {(end or datetime.utcnow()):%Y-%m-%d %H:%M} UTC', flush=True)

    conn = get_db()
    cur = conn.cursor(dictionary=True)
    try:
        missing = missing_units(cur, STORES.get(a.store), start, end, a.tracking)
        print(f'Packages with lottery units without a book: {len(missing)}', flush=True)
        if not missing:
            return
        oms = oms_orders(cur, {t for _, t in missing})
        in_oms = {k: v for k, v in missing.items() if k[1] in oms}
        print(f'  in OMS (not cancelled): {len(in_oms)}  ·  not in OMS: {len(missing) - len(in_oms)} (skipped)')
        if not in_oms:
            return
        client = OmsClient(os.environ.get('OMS_APP_KEY', ''), os.environ.get('OMS_APP_SECRET', ''))
        products = oms_products(client, [oms[t] for _, t in in_oms])

        # Package contents as OMS View builds them: other lines' SKUs and bundle books, plus
        # giveaway units (seller_sku = book still assigned, '' = lost).
        contents = _package_contents(cur, [(s, t) for s, t in in_oms])
        contents = {(s, t.upper()): v for (s, t), v in contents.items()}
        known_isbns = set()
        plan, problems = [], []
        for key, units in in_oms.items():
            store_id, tracking = key
            row = oms[tracking]
            shipped = products.get(row['oms_order_no'])
            if not shipped:
                problems.append((tracking, 'no product list from OMS'))
                continue
            expected = Counter()
            for li in contents.get(key, []):
                sku = (li.get('seller_sku') or '').strip()
                if sku:
                    expected[sku] += int(li.get('quantity') or 0)
            left = shipped - expected
            books = sorted(left.elements())
            if len(books) != len(units):
                problems.append((tracking, f'{len(units)} missing unit(s) but {len(books)} leftover book(s) '
                                           f'{dict(left)}; OMS {dict(shipped)}; others {dict(expected)}'))
                continue
            # locked_at = when the OMS order was created, Beijing time -> UTC like our other columns
            when = (row['oms_create_time'].replace(tzinfo=OMS_TZ).astimezone(timezone.utc).replace(tzinfo=None)
                    if row['oms_create_time'] else datetime.utcnow())
            for unit, isbn in zip(units, books):
                plan.append(unit + (isbn, when, tracking))
                known_isbns.add(isbn)

        if known_isbns:
            ok = {r['isbn'] for r in rows(cur, f"SELECT isbn FROM book_sku WHERE isbn IN ({','.join(['%s'] * len(known_isbns))})",
                                          list(known_isbns))}
            bad = [p for p in plan if p[4] not in ok]
            if bad:
                for p in bad:
                    problems.append((p[6], f'ISBN {p[4]} is not in book_sku'))
                plan = [p for p in plan if p[4] in ok]

        for s, o, l, u, isbn, when, tracking in plan:
            print(f'  {"TU" if s == 1 else "VB"} {tracking}  order {o} line {l} #{u}  ->  {isbn}')
        print(f'\nTo restore: {len(plan)} book(s) in {len({p[6] for p in plan})} package(s)')
        if problems:
            print(f'Skipped (check by hand): {len(problems)}')
            for tracking, why in problems:
                print(f'  {tracking}: {why}')

        if not a.apply:
            print('\nPreview only. Run again with --apply to write.')
            return
        w = conn.cursor()
        try:
            w.executemany("""INSERT IGNORE INTO giveaway_assignments
                (store_id, order_id, line_item_id, unit_no, isbn, locked, locked_at, assigned_by, assigned_at)
                VALUES (%s, %s, %s, %s, %s, 1, %s, 'recovered', UTC_TIMESTAMP())""",
                          [(s, o, l, u, isbn, when) for s, o, l, u, isbn, when, _ in plan])
            conn.commit()
            print(f'Written: {w.rowcount} row(s).')
        finally:
            w.close()
    finally:
        cur.close()
        conn.close()


if __name__ == '__main__':
    main()
