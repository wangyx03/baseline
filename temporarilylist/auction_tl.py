"""Flask blueprint: Auction match (OFFICE live recordings <-> TikTok auction orders).

During an OFFICE live auction the book is scanned (sku_recording) a few seconds AFTER
TikTok creates the order. Orders are put in order-time order, scans in recording order
(session, round, seq), and both are paired by position: 1st order <-> 1st scan, 2nd <-> 2nd,
... (quantities > 1 take one position per unit). Times are never used to pair; the gap
(scan - order) is only shown, and turns red from the first missed / extra scan on.

Fixes change the recording itself, through the SKU Recording API (same seq handling and
recording log as the Recording page):
  - Delete scan  -> DELETE /api/recordings/<id>          (later seq of that round move up)
  - Add scan     -> POST /api/recordings/insert-before    (before this row's scan)
                    POST /api/record                      (at the end, when the row has no scan)
                    then /auction/added sets its time to order time + 1 s and the remark.
  - Confirm      -> sku_recording.tk_order_id = the order. Confirmed scans are paired with their
                    order directly and leave the positional queue; Unconfirm clears it.

Column (added by hand):
    ALTER TABLE sku_recording ADD COLUMN tk_order_id VARCHAR(64) DEFAULT NULL,
                              ADD INDEX idx_sr_tk_order (tk_order_id);

Access: Auction Match module (MODULE_AUCTION_MATCH = 12); Add / Delete scan also need the Recording module.
"""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, jsonify, render_template, request, url_for

from db import get_db
from permissions.permissions import MODULE_AUCTION_MATCH, MODULE_TIKTOK_ORDERS, has_module, module_required

bp = Blueprint('auction', __name__, url_prefix='/auction', template_folder='templates')

TIME_ZONES = {
    'America/New_York': 'ET',
    'America/Chicago': 'CT',
    'America/Denver': 'MT',
    'America/Los_Angeles': 'PT',
    'UTC': 'UTC',
}
STORES = {'TU': 1, 'VB': 2}
SCAN_GRACE_SEC = 120        # scans up to this long after the end of the range still count
MAX_UNITS = 3000
ADDED_REMARK = 'added in Auction Match'


@bp.before_request
@module_required(MODULE_AUCTION_MATCH)
def require_access():
    pass


def _rows(cur, sql, args=()):
    cur.execute(sql, list(args))
    return cur.fetchall()


def _ph(values):
    return ','.join(['%s'] * len(values))


def _hour(value, lo, hi):
    try:
        h = int(value)
    except (TypeError, ValueError):
        return None
    return h if lo <= h <= hi else None


def _day(value, default):
    try:
        return date.fromisoformat(value) if value else default
    except ValueError:
        return default


def _params(args, cur):
    """Normalized filter values. First visit (no f=1): Order Type AUCTION, Warehouse BOMIE Office
    (the store's warehouse named "... office"), every other filter All."""
    first = args.get('f') != '1'
    tz_name = args.get('tz') if args.get('tz') in TIME_ZONES else 'America/New_York'
    tz = ZoneInfo(tz_name)
    store = args.get('store') if args.get('store') in STORES else 'VB'
    store_id = STORES[store]
    today = datetime.now(tz).date()
    d_from = _day(args.get('from'), today)
    d_to = _day(args.get('to'), today)
    h_from, h_to = _hour(args.get('from_hour'), 0, 23), _hour(args.get('to_hour'), 1, 24)
    start = datetime.combine(d_from, time.min, tzinfo=tz) + timedelta(hours=h_from or 0)
    end = datetime.combine(d_to, time.min, tzinfo=tz) + timedelta(hours=24 if h_to is None else h_to)
    utc = lambda d: d.astimezone(timezone.utc).replace(tzinfo=None)

    warehouses = _rows(cur, 'SELECT warehouse_id, warehouse FROM warehouses WHERE store_id=%s ORDER BY warehouse',
                       (store_id,))
    if first:
        otypes = ['AUCTION']
        whs = [w['warehouse_id'] for w in warehouses if 'office' in (w['warehouse'] or '').lower()]
        statuses = []                      # All
    else:
        otypes = list(dict.fromkeys(v for v in args.getlist('otype') if v and len(v) <= 64))
        whs = list(dict.fromkeys(v for v in args.getlist('wh') if v and len(v) <= 64))
        statuses = list(dict.fromkeys(v for v in args.getlist('status') if v and len(v) <= 64))
    sessions = list(dict.fromkeys(v for v in args.getlist('session') if v and len(v) <= 50))
    try:
        max_delay = max(1, min(600, int(args.get('max_delay') or 30)))
    except ValueError:
        max_delay = 30
    # TK SS range: only order lines whose Seller SKU is a number in [ss_min, ss_max] are listed.
    # First visit 1-300; both boxes empty = no TK SS filter.
    ss_min = 1 if first else _int(args.get('ss_min'))
    ss_max = 300 if first else _int(args.get('ss_max'))
    # Scanned book view filter: '' all rows, 'missing' only scans whose SKU has no title in book_sku,
    # 'found' only scans with a title. View only: pairing always runs on the full list.
    book = args.get('book') if args.get('book') in ('missing', 'found') else ''
    return {
        'store': store, 'store_id': store_id, 'tz': tz_name, 'tz_label': TIME_ZONES[tz_name], 'tzinfo': tz,
        'from': d_from.isoformat(), 'to': d_to.isoformat(),
        'from_hour': '' if h_from is None else str(h_from), 'to_hour': '' if h_to in (None, 24) else str(h_to),
        'start': utc(start), 'end': utc(end), 'otypes': otypes, 'whs': whs, 'statuses': statuses,
        'sessions': sessions, 'max_delay': max_delay, 'warehouses': warehouses,
        'ss_min': ss_min, 'ss_max': ss_max, 'book': book,
    }


def _order_where(p, omit=()):
    where = ['o.store_id=%s', 'o.create_time >= %s', 'o.create_time < %s']
    args = [p['store_id'], p['start'], p['end']]
    if p['otypes'] and 'otype' not in omit:
        named = [v for v in p['otypes'] if v != '__null__']
        parts = []
        if named:
            parts.append(f'o.order_type IN ({_ph(named)})')
            args += named
        if '__null__' in p['otypes']:
            parts.append("COALESCE(TRIM(o.order_type), '') = ''")
        where.append('(' + ' OR '.join(parts) + ')')
    if p['whs'] and 'wh' not in omit:
        where.append(f'o.warehouse_id IN ({_ph(p["whs"])})')
        args += p['whs']
    if p['statuses'] and 'status' not in omit:
        where.append(f'o.status IN ({_ph(p["statuses"])})')
        args += p['statuses']
    return ' AND '.join(where), args


def _orders(cur, p):
    where, args = _order_where(p)
    if p['ss_min'] is not None or p['ss_max'] is not None:
        where += " AND TRIM(i.seller_sku) REGEXP '^[0-9]+$'"
        if p['ss_min'] is not None:
            where += ' AND CAST(TRIM(i.seller_sku) AS UNSIGNED) >= %s'
            args = args + [p['ss_min']]
        if p['ss_max'] is not None:
            where += ' AND CAST(TRIM(i.seller_sku) AS UNSIGNED) <= %s'
            args = args + [p['ss_max']]
    lines = _rows(cur, f"""
        SELECT o.order_id, o.status, o.create_time, o.buyer_nickname, i.line_item_id, i.seller_sku,
               i.product_name, GREATEST(COALESCE(i.quantity, 1), 1) AS quantity
        FROM tkorders o JOIN tkorders_items i ON i.store_id=o.store_id AND i.order_id=o.order_id
        WHERE {where}
        ORDER BY o.create_time, CAST(i.seller_sku AS UNSIGNED), o.order_id, i.id
        LIMIT %s""", args + [MAX_UNITS])
    return [dict(l, unit=u) for l in lines for u in range(1, int(l['quantity']) + 1)]


def _sessions(cur, p):
    """OFFICE live sessions of the store with scans in the range: [(live_id, count)]."""
    return _rows(cur, f"""
        SELECT r.live_id, COUNT(*) AS n
        FROM sku_recording r
        JOIN live_sessions s ON s.week_id=r.week_id AND s.store_id=r.store_id AND s.live_id=r.live_id
        WHERE r.store_id=%s AND s.inventory_source='OFFICE'
          AND r.recorded_at >= %s AND r.recorded_at < %s
        GROUP BY r.live_id ORDER BY MIN(r.recorded_at)""",
        (p['store_id'], p['start'], p['end'] + timedelta(seconds=SCAN_GRACE_SEC)))


def _scans(cur, p, order_ids):
    """Scans in the range (OFFICE sessions, chosen sessions) plus every scan confirmed to one
    of `order_ids`, in recording order: session start, round, seq."""
    in_range = ["r.recorded_at >= %s", "r.recorded_at < %s", "s.inventory_source='OFFICE'"]
    args = [p['start'], p['end'] + timedelta(seconds=SCAN_GRACE_SEC)]
    if p['sessions']:
        in_range.append(f'r.live_id IN ({_ph(p["sessions"])})')
        args += p['sessions']
    cond = '(' + ' AND '.join(in_range) + ')'
    if order_ids:
        cond = f'({cond} OR r.tk_order_id IN ({_ph(order_ids)}))'
        args += order_ids
    rows = _rows(cur, f"""
        SELECT r.recording_id, r.week_id, r.sku, GREATEST(COALESCE(r.quantity, 1), 1) AS quantity, r.live_id,
               r.round_no, r.seq, r.recorded_at, r.remark, r.tk_order_id, b.book_title
        FROM sku_recording r
        JOIN live_sessions s ON s.week_id=r.week_id AND s.store_id=r.store_id AND s.live_id=r.live_id
        LEFT JOIN book_sku b ON b.isbn = r.sku
        WHERE r.store_id=%s AND {cond}
        LIMIT %s""", [p['store_id']] + args + [MAX_UNITS])
    first_seen = {}
    for r in sorted(rows, key=lambda r: r['recorded_at']):
        first_seen.setdefault(r['live_id'], r['recorded_at'])
    rows.sort(key=lambda r: (first_seen[r['live_id']], r['live_id'], r['round_no'] or 0,
                             r['seq'] is None, r['seq'] or 0, r['recording_id']))
    return [dict(r, unit=u) for r in rows for u in range(1, int(r['quantity']) + 1)]


def is_auction_line(o):
    """Auction books carry the temporary auction link number as Seller SKU. Lines without a
    numeric Seller SKU (tote bags and other non-book goods) are shown but never take a scan."""
    return str(o.get('seller_sku') or '').strip().isdigit()


def pair(orders, scans):
    """Rows in order sequence. Confirmed scans go with their order; the rest pair by position."""
    confirmed = {}
    for s in scans:
        if s['tk_order_id']:
            confirmed.setdefault(str(s['tk_order_id']), []).append(s)
    free = [s for s in scans if not s['tk_order_id']]
    used_confirmed = set()
    rows, k = [], 0
    for o in orders:
        mine = confirmed.get(str(o['order_id']))
        if mine:
            s = mine.pop(0)
            used_confirmed.add(id(s))
            rows.append({'kind': 'confirmed', 'order': o, 'scan': s})
            continue
        if not is_auction_line(o):
            rows.append({'kind': 'nonbook', 'order': o, 'scan': None})
            continue
        s = free[k] if k < len(free) else None
        k += 1
        rows.append({'kind': 'pair', 'order': o, 'scan': s})
    rows += [{'kind': 'pair', 'order': None, 'scan': s} for s in free[k:]]
    # Confirmed to an order that is not in this list (other filters / more units than the order).
    rows += [{'kind': 'elsewhere', 'order': None, 'scan': s}
             for s in scans if s['tk_order_id'] and id(s) not in used_confirmed]
    return rows


def _fmt(dt, tz):
    return dt.replace(tzinfo=timezone.utc).astimezone(tz).strftime('%m-%d %I:%M:%S %p') if dt else ''


@bp.get('/')
def page():
    conn = get_db()
    cur = conn.cursor(dictionary=True)
    try:
        p = _params(request.args, cur)
        st_where, st_args = _order_where(p, omit={'status'})
        status_rows = _rows(cur, f"""SELECT o.status AS value, COUNT(*) AS n FROM tkorders o
            WHERE {st_where} GROUP BY o.status ORDER BY n DESC""", st_args)
        ot_where, ot_args = _order_where(p, omit={'otype'})
        otype_rows = _rows(cur, f"""SELECT COALESCE(NULLIF(TRIM(o.order_type), ''), '__null__') AS value, COUNT(*) AS n
            FROM tkorders o WHERE {ot_where} GROUP BY 1 ORDER BY n DESC""", ot_args)
        wh_where, wh_args = _order_where(p, omit={'wh'})
        wh_counts = {r['warehouse_id']: r['n'] for r in _rows(cur, f"""SELECT o.warehouse_id, COUNT(*) AS n
            FROM tkorders o WHERE {wh_where} GROUP BY o.warehouse_id""", wh_args)}
        orders = _orders(cur, p)
        sessions = _sessions(cur, p)
        scans = _scans(cur, p, list(dict.fromkeys(str(o['order_id']) for o in orders)))
    finally:
        cur.close()
        conn.close()

    tz = p['tzinfo']
    rows = pair(orders, scans)
    first_bad = None
    stats = {'confirmed': 0, 'ok': 0, 'bad': 0, 'no_scan': 0, 'no_order': 0, 'elsewhere': 0, 'nonbook': 0,
             'orders': len(orders), 'scans': len(scans)}
    ctx = None                          # last scan seen: session / round for "Add scan" at the end
    for n, r in enumerate(rows):
        r['n'] = n
        o, s = r['order'], r['scan']
        if s:
            ctx = s
        r['ctx'] = ctx
        r['order_time'] = _fmt(o['create_time'], tz) if o else ''
        r['scan_time'] = _fmt(s['recorded_at'], tz) if s else ''
        r['delta'] = int((s['recorded_at'] - o['create_time']).total_seconds()) if o and s else None
        if r['kind'] in ('confirmed', 'elsewhere', 'nonbook'):
            r['status'] = r['kind']
        elif o and s:
            r['status'] = 'bad' if (r['delta'] < -2 or r['delta'] > p['max_delay']) else 'ok'
        else:
            r['status'] = 'no_scan' if o else 'no_order'
        stats[r['status']] += 1
        if r['status'] in ('bad', 'no_scan', 'no_order') and first_bad is None:
            first_bad = n
    if p['book']:
        want_title = p['book'] == 'found'
        rows = [r for r in rows if r['scan'] and bool((r['scan'].get('book_title') or '').strip()) == want_title]
        first_bad = next((r['n'] for r in rows if r['status'] in ('bad', 'no_scan', 'no_order')), None)
        stats['shown'] = len(rows)
    return render_template(
        'auctiontl.html', rows=rows, stats=stats, first_bad=first_bad,
        values={k: v for k, v in p.items() if k not in ('tzinfo', 'warehouses', 'start', 'end')},
        time_zones=TIME_ZONES, stores=list(STORES),
        otype_options=[(r['value'], 'Unspecified' if r['value'] == '__null__' else r['value'], r['n']) for r in otype_rows]
                      + [(v, v, 0) for v in p['otypes'] if v not in {r['value'] for r in otype_rows}],
        wh_options=[(w['warehouse_id'], w['warehouse'] or w['warehouse_id'], wh_counts.get(w['warehouse_id'], 0))
                    for w in p['warehouses']],
        status_options=[(r['value'] or '', r['n']) for r in status_rows],
        session_options=[(s['live_id'], s['n']) for s in sessions],
        recording_api={'record': url_for('recording.record'),
                       'insert_before': url_for('recording.insert_recording_before'),
                       'delete': url_for('recording.delete_recording', recording_id=0),
                       'update': url_for('recording.update_recording', recording_id=0)},
        extra_nav_links=([{'label': 'Orders', 'url': url_for('orders.page')}]
                         if has_module(MODULE_TIKTOK_ORDERS) else []))


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@bp.post('/confirm')
def confirm():
    """body.pairs = [{recording_id, order_id}], store_id. Writes tk_order_id on unconfirmed scans.
    A scan with quantity > 1 can belong to one order only."""
    body = request.get_json(silent=True) or {}
    store_id = _int(body.get('store_id'))
    wanted = {}
    for item in body.get('pairs') or []:
        rid, oid = _int(item.get('recording_id')), str(item.get('order_id') or '').strip()
        if not rid or not oid or len(oid) > 64:
            return jsonify(error='bad pair'), 400
        wanted.setdefault(rid, set()).add(oid)
    split = [rid for rid, oids in wanted.items() if len(oids) > 1]
    if split:
        return jsonify(error=f'Scan {split[0]} has quantity > 1 and would go to different orders. '
                             'Fix that recording first.'), 409
    if not wanted or store_id is None:
        return jsonify(error='nothing to confirm'), 400
    conn = get_db()
    cur = conn.cursor()
    done = 0
    try:
        for rid, oids in wanted.items():
            cur.execute("""UPDATE sku_recording SET tk_order_id=%s
                WHERE recording_id=%s AND store_id=%s AND tk_order_id IS NULL""", (next(iter(oids)), rid, store_id))
            done += cur.rowcount
        conn.commit()
    finally:
        cur.close()
        conn.close()
    return jsonify(confirmed=done)


@bp.post('/unconfirm')
def unconfirm():
    """body.recording_id (one row) or body.recording_ids (Unconfirm selected), store_id."""
    body = request.get_json(silent=True) or {}
    store_id = _int(body.get('store_id'))
    ids = body.get('recording_ids') if isinstance(body.get('recording_ids'), list) else [body.get('recording_id')]
    ids = list(dict.fromkeys(i for i in (_int(v) for v in ids) if i))
    if not ids or store_id is None:
        return jsonify(error='bad request'), 400
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(f'UPDATE sku_recording SET tk_order_id=NULL WHERE store_id=%s AND recording_id IN ({_ph(ids)})',
                    [store_id] + ids)
        done = cur.rowcount
        conn.commit()
    finally:
        cur.close()
        conn.close()
    return jsonify(ok=True, unconfirmed=done)


@bp.get('/books')
def books():
    """Book search for Add / Edit: a code (digits, or letters + digits like a sticker barcode)
    matches the ISBN / code prefix, otherwise every word must be in the title or author.
    Up to 20 rows."""
    q = (request.args.get('q') or '').strip()[:100]
    if len(q) < 2:
        return jsonify(books=[])
    conn = get_db()
    cur = conn.cursor(dictionary=True)
    try:
        code = q.replace('-', '').replace(' ', '').upper()
        if code.isdigit() or (code.isalnum() and any(c.isdigit() for c in code) and len(code) >= 6):
            # ISBN, or a sticker code such as M0D2097329341: match the code prefix
            # (and, for codes with letters, also titles, in case it was a word).
            rows = _rows(cur, """SELECT isbn, book_title, book_author, book_format FROM book_sku
                WHERE isbn LIKE %s ORDER BY isbn LIMIT 20""", (code + '%',))
        else:
            words = [w for w in q.split() if w][:6]
            cond = ' AND '.join(["CONCAT_WS(' ', book_title, book_author) LIKE %s"] * len(words))
            rows = _rows(cur, f"""SELECT isbn, book_title, book_author, book_format FROM book_sku
                WHERE {cond}
                ORDER BY (book_title LIKE %s) DESC, CHAR_LENGTH(book_title), book_title LIMIT 20""",
                [f'%{w}%' for w in words] + [q + '%'])
    finally:
        cur.close()
        conn.close()
    return jsonify(books=rows)


@bp.post('/added')
def added():
    """After Add scan: put the new scan 1 s after its order (so the gap reads +1s) and mark it.
    Only a scan created in the last 10 minutes without a remark is changed."""
    body = request.get_json(silent=True) or {}
    rid, store_id = _int(body.get('recording_id')), _int(body.get('store_id'))
    oid = str(body.get('order_id') or '').strip()
    if not rid or store_id is None or not oid:
        return jsonify(error='bad request'), 400
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("""UPDATE sku_recording r
            JOIN tkorders o ON o.store_id=r.store_id AND o.order_id=%s
            SET r.recorded_at = o.create_time + INTERVAL 1 SECOND, r.remark = %s
            WHERE r.recording_id=%s AND r.store_id=%s AND r.remark IS NULL
              AND r.recorded_at >= UTC_TIMESTAMP() - INTERVAL 10 MINUTE""", (oid, ADDED_REMARK, rid, store_id))
        conn.commit()
    finally:
        cur.close()
        conn.close()
    return jsonify(ok=True)
