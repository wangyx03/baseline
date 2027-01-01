"""Edit SKU of one TikTok order, from the Orders page (Orders View / OMS View).

Every book of an order is kept in exactly one place, and an edit goes there:
  - AUCTION link lines confirmed on Auction Match -> sku_recording (tk_order_id).
    Editing changes the SKU of that scan, logged like an edit on the SKU Recording page,
    so pairing, display, export and inventory all keep one value.
  - Lottery lines (ZERO_LOTTERY / unspecified, no Seller SKU) -> giveaway_assignments,
    through the Giveaway Pool "Set" rule (pool book, short-stock warning, locked units).
  - Everything else -> sku_manual. The rows of a line replace that line's books
    (several rows = several books for that line).

Order of precedence when shipping (Create package, Download OMS Excel) and on the page:
manual > Auction Match > bundle contents / giveaway book > TikTok Seller SKU.

An order with a package already in OMS (its latest outbound order is not cancelled)
cannot be edited.

Table (created on the first save if missing):
    CREATE TABLE sku_manual (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
        store_id SMALLINT UNSIGNED NOT NULL,
        order_id VARCHAR(64) NOT NULL,
        line_item_id VARCHAR(64) NOT NULL DEFAULT '',
        seller_sku VARCHAR(128) NOT NULL,
        quantity INT UNSIGNED NOT NULL DEFAULT 1,
        note VARCHAR(255) DEFAULT NULL,
        created_by VARCHAR(64) DEFAULT NULL,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        KEY idx_sku_manual_order (store_id, order_id)
    );
"""
from flask import Blueprint, jsonify, request
from flask_login import current_user
import mysql.connector

from db import get_db
from giveaway import service as giveaway
from permissions.permissions import module_required, MODULE_TIKTOK_ORDERS

bp = Blueprint('order_manual', __name__, url_prefix='/orders/manual')

MAX_BOOKS = 50          # books per line
MAX_QTY = 999

CREATE_SQL = """CREATE TABLE IF NOT EXISTS sku_manual (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    store_id SMALLINT UNSIGNED NOT NULL,
    order_id VARCHAR(64) NOT NULL,
    line_item_id VARCHAR(64) NOT NULL DEFAULT '',
    seller_sku VARCHAR(128) NOT NULL,
    quantity INT UNSIGNED NOT NULL DEFAULT 1,
    note VARCHAR(255) DEFAULT NULL,
    created_by VARCHAR(64) DEFAULT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_sku_manual_order (store_id, order_id)
)"""


_table_ready = False


def ensure_table():
    """Create sku_manual once per process (own connection, so no caller's transaction is
    committed by the implicit commit of CREATE TABLE)."""
    global _table_ready
    if _table_ready:
        return
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(CREATE_SQL)
        conn.commit()
        _table_ready = True
    finally:
        cur.close()
        conn.close()


@bp.before_request
@module_required(MODULE_TIKTOK_ORDERS)
def require_orders_access():
    pass


# ---- shared helpers (also used by orders_search) ------------------------------------------

def _rows(cur, sql, args=()):
    cur.execute(sql, args)
    return cur.fetchall()


def norm_sku(value):
    """Scanner / typed SKU -> stored form: spaces and hyphens removed, upper-case."""
    return str(value or '').replace('-', '').replace(' ', '').strip().upper()


def is_auction_link(li):
    """TikTok line of an AUCTION order whose Seller SKU is the temporary link number."""
    sku = str(li.get('seller_sku') or '').strip()
    return str(li.get('order_type') or '').upper() == 'AUCTION' and sku.isdigit() and len(sku) <= 4


def manual_rows(cur, order_keys):
    """{(store_id, order_id): {line_item_id: [{'sku', 'qty', 'note', 'title'}]}}.
    Empty when the sku_manual table does not exist yet."""
    keys = list(dict.fromkeys((int(s), str(o)) for s, o in order_keys if o))
    out = {}
    if keys:
        ensure_table()
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        try:
            rows = _rows(cur, f"""
                SELECT m.store_id, m.order_id, m.line_item_id, m.seller_sku, m.quantity, m.note,
                       b.book_title
                FROM sku_manual m LEFT JOIN book_sku b ON b.isbn = m.seller_sku
                WHERE (m.store_id, m.order_id) IN ({','.join(['(%s,%s)'] * len(chunk))})
                ORDER BY m.id""", [v for k in chunk for v in k])
        except mysql.connector.errors.Error as exc:
            if exc.errno == 1146:       # table not created yet
                return {}
            raise
        for r in rows:
            out.setdefault((r['store_id'], str(r['order_id'])), {}).setdefault(
                str(r['line_item_id'] or ''), []).append(
                {'sku': r['seller_sku'], 'qty': int(r['quantity'] or 1), 'note': r['note'],
                 'title': r['book_title']})
    return out


def auction_scans(cur, order_keys):
    """{(store_id, order_id): [scan rows]} confirmed on Auction Match, in recording order."""
    keys = list(dict.fromkeys((int(s), str(o)) for s, o in order_keys if o))
    out = {}
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        try:
            rows = _rows(cur, f"""
                SELECT r.recording_id, r.week_id, r.store_id, r.live_id, r.round_no, r.seq,
                       r.sku, GREATEST(COALESCE(r.quantity, 1), 1) AS quantity, r.remark,
                       r.tk_order_id, b.book_title
                FROM sku_recording r LEFT JOIN book_sku b ON b.isbn = r.sku
                WHERE (r.store_id, r.tk_order_id) IN ({','.join(['(%s,%s)'] * len(chunk))})
                ORDER BY r.round_no, r.seq, r.recording_id""", [v for k in chunk for v in k])
        except mysql.connector.errors.Error as exc:
            if exc.errno == 1054:       # tk_order_id column not added yet
                return {}
            raise
        for r in rows:
            out.setdefault((r['store_id'], str(r['tk_order_id'])), []).append(r)
    return out


def _locked_trackings(cur, trackings):
    """Trackings whose latest OMS outbound order exists and is not cancelled (status 4)."""
    keys = list(dict.fromkeys(str(t).strip().upper() for t in trackings if str(t or '').strip()))
    if not keys:
        return []
    latest = {}
    for r in _rows(cur, f"""
        SELECT tracking_number, status FROM oms_outbound_orders
        WHERE tracking_number IN ({','.join(['%s'] * len(keys))})
        ORDER BY COALESCE(oms_update_time, oms_create_time, synced_at) ASC, id ASC""", keys):
        latest[r['tracking_number']] = str(r['status'] or '')
    return [t for t in keys if t in latest and latest[t] != '4']


def _user():
    return (getattr(current_user, 'username', None) or str(current_user.get_id()))[:64]


def _order_lines(cur, store_id, order_id):
    return _rows(cur, """
        SELECT i.line_item_id, i.sku_id, i.seller_sku, i.product_name, i.quantity,
               i.tracking_number, o.order_type, o.status AS order_status
        FROM tkorders_items i
        JOIN tkorders o ON o.store_id = i.store_id AND o.order_id = i.order_id
        WHERE i.store_id = %s AND i.order_id = %s
        ORDER BY i.id""", (store_id, order_id))


def _check_editable(cur, store_id, order_id):
    """(lines, error). error is set when the order is unknown or already in OMS."""
    lines = _order_lines(cur, store_id, order_id)
    if not lines:
        return lines, 'Order not found.'
    locked = _locked_trackings(cur, [li['tracking_number'] for li in lines])
    if locked:
        return lines, ('Already in OMS (' + ', '.join(locked) + '). '
                       'Cancel the OMS outbound order first to change its books.')
    return lines, None


def _titles(cur, skus):
    skus = list(dict.fromkeys(s for s in skus if s))
    if not skus:
        return {}
    return {r['isbn']: r['book_title'] for r in _rows(
        cur, f"SELECT isbn, book_title FROM book_sku WHERE isbn IN ({','.join(['%s'] * len(skus))})", skus)}


def _bundle_parts(cur, store_id, lines):
    ids = list(dict.fromkeys(li['sku_id'] for li in lines if li.get('sku_id')))
    if not ids:
        return {}
    try:
        rows = _rows(cur, f"""
            SELECT bundle_sku_id, component_seller_sku, component_title, sku_count
            FROM tkproducts_bundle_items
            WHERE store_id = %s AND bundle_sku_id IN ({','.join(['%s'] * len(ids))})
            ORDER BY component_title""", [store_id] + ids)
    except mysql.connector.errors.Error as exc:
        if exc.errno == 1146:
            return {}
        raise
    out = {}
    for r in rows:
        out.setdefault(r['bundle_sku_id'], []).append(r)
    return out


# ---- routes ---------------------------------------------------------------------------------

@bp.get('/<int:store_id>/<order_id>')
def detail(store_id, order_id):
    """Every line of the order with its current books and where they are kept."""
    conn = get_db()
    cur = conn.cursor(dictionary=True)
    try:
        lines, error = _check_editable(cur, store_id, order_id)
        if not lines:
            return jsonify(error=error), 404
        key = (store_id, str(order_id))
        manual = manual_rows(cur, [key]).get(key, {})
        scans = auction_scans(cur, [key]).get(key, [])
        parts = _bundle_parts(cur, store_id, lines)
        lottery = [li for li in lines if giveaway.is_lottery_type(li['order_type'])
                   and not (li['seller_sku'] or '').strip() and not parts.get(li['sku_id'])]
        lottery_ids = {str(li['line_item_id']) for li in lottery}
        try:
            gifts = giveaway.assignments_for(cur, [(store_id, order_id, li['line_item_id'])
                                                   for li in lottery]) if lottery else {}
        except mysql.connector.errors.Error as exc:
            if exc.errno != 1146:
                raise
            gifts = {}
        titles = _titles(cur, [li['seller_sku'] for li in lines])
        out, scans_shown = [], False
        for li in lines:
            lid = str(li['line_item_id'])
            qty = max(int(li['quantity'] or 1), 1)
            row = {'line_item_id': lid, 'product_name': li['product_name'],
                   'seller_sku': li['seller_sku'] or '', 'quantity': qty,
                   'tracking': li['tracking_number'] or ''}
            if lid in manual:
                row.update(source='manual', books=manual[lid])
            elif is_auction_link(li):
                if scans and not scans_shown:
                    scans_shown = True
                    row.update(source='auction', scans=[
                        {'recording_id': s['recording_id'], 'sku': s['sku'], 'title': s['book_title'],
                         'qty': int(s['quantity']), 'where': f"{s['live_id']} · R{s['round_no']} · {s['seq']}"}
                        for s in scans])
                else:
                    row.update(source='auction_open', books=[])
            elif parts.get(li['sku_id']):
                row.update(source='bundle', books=[
                    {'sku': c['component_seller_sku'] or '', 'title': c['component_title'],
                     'qty': qty * int(c['sku_count'] or 1)} for c in parts[li['sku_id']]])
            elif lid in lottery_ids:
                units = {a['unit_no']: a for a in gifts.get((store_id, str(order_id), lid), [])}
                row.update(source='giveaway', units=[
                    {'unit_no': u, 'isbn': (units.get(u) or {}).get('isbn') or '',
                     'title': (units.get(u) or {}).get('book_title'),
                     'locked': bool((units.get(u) or {}).get('locked'))} for u in range(1, qty + 1)])
            else:
                sku = (li['seller_sku'] or '').strip()
                row.update(source='tiktok',
                           books=[{'sku': sku, 'title': titles.get(sku), 'qty': qty}] if sku else [])
            out.append(row)
        return jsonify(store_id=store_id, order_id=str(order_id), order_type=lines[0]['order_type'],
                       editable=error is None, locked_reason=error, lines=out)
    finally:
        cur.close()
        conn.close()


@bp.get('/books')
def books():
    """Book search for the Edit SKU inputs (same rule as Auction Match): a code (digits, or
    letters + digits like a sticker barcode) matches the ISBN / code prefix, otherwise every
    word must be in the title or author. Up to 20 rows."""
    q = (request.args.get('q') or '').strip()[:100]
    if len(q) < 2:
        return jsonify(books=[])
    conn = get_db()
    cur = conn.cursor(dictionary=True)
    try:
        code = q.replace('-', '').replace(' ', '').upper()
        if code.isdigit() or (code.isalnum() and any(c.isdigit() for c in code) and len(code) >= 6):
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


def _body():
    body = request.get_json(silent=True) or {}
    try:
        store_id = int(body.get('store_id'))
    except (TypeError, ValueError):
        raise ValueError('store_id is required.')
    order_id = str(body.get('order_id') or '').strip()
    if not order_id or len(order_id) > 64:
        raise ValueError('order_id is required.')
    return body, store_id, order_id


@bp.post('/line')
def save_line():
    """Replace the manual books of one line (line_item_id).
    An empty list removes the override: the line goes back to its normal source."""
    try:
        body, store_id, order_id = _body()
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    line_item_id = str(body.get('line_item_id') or '').strip()
    if not line_item_id:
        return jsonify(error='line_item_id is required.'), 400
    note = (str(body.get('note') or '').strip() or None)
    if note and len(note) > 255:
        return jsonify(error='Note is longer than 255 characters.'), 400
    books = []
    for b in body.get('books') or []:
        if not isinstance(b, dict):
            continue
        sku = norm_sku(b.get('sku'))
        if not sku:
            continue
        if len(sku) > 128:
            return jsonify(error=f'SKU too long: {sku[:30]}…'), 400
        try:
            qty = int(b.get('qty') or 1)
        except (TypeError, ValueError):
            return jsonify(error=f'Quantity of {sku} is not a number.'), 400
        if not 1 <= qty <= MAX_QTY:
            return jsonify(error=f'Quantity of {sku} must be 1-{MAX_QTY}.'), 400
        books.append((sku, qty))
    if len(books) > MAX_BOOKS:
        return jsonify(error=f'At most {MAX_BOOKS} books.'), 400
    conn = get_db()
    cur = conn.cursor(dictionary=True)
    try:
        lines, error = _check_editable(cur, store_id, order_id)
        if error:
            return jsonify(error=error), 409 if lines else 404
        if not any(str(li['line_item_id']) == line_item_id for li in lines):
            return jsonify(error='Line item not found in this order.'), 404
        if books:     # deleting manual books is always allowed
            line = next(li for li in lines if str(li['line_item_id']) == line_item_id)
            if giveaway.is_lottery_type(line['order_type']) and not (line['seller_sku'] or '').strip():
                parts = _bundle_parts(cur, store_id, [line])
                if not parts.get(line['sku_id']):
                    return jsonify(error='Giveaway line: change its book in the giveaway section.'), 400
            if is_auction_link(line) and auction_scans(cur, [(store_id, order_id)]).get((store_id, order_id)):
                return jsonify(error='Confirmed on Auction Match: change the scanned book instead.'), 400
        ensure_table()
        cur.execute('DELETE FROM sku_manual WHERE store_id = %s AND order_id = %s AND line_item_id = %s',
                    (store_id, order_id, line_item_id))
        user = _user()
        for sku, qty in books:
            cur.execute("""INSERT INTO sku_manual
                (store_id, order_id, line_item_id, seller_sku, quantity, note, created_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (store_id, order_id, line_item_id, sku, qty, note, user))
        conn.commit()
        return jsonify(ok=True, saved=len(books))
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


@bp.post('/recording')
def save_recording():
    """Change the SKU of a scan confirmed to this order (same rules and log as SKU Recording)."""
    from recording.recording import check_scan_sku
    from recording.recording_log import write_recording_log
    try:
        body, store_id, order_id = _body()
        recording_id = int(body.get('recording_id'))
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc) or 'recording_id is required.'), 400
    sku, sku_error = check_scan_sku(body.get('sku'))
    if sku_error:
        return jsonify(error=sku_error), 400
    conn = get_db()
    cur = conn.cursor(dictionary=True)
    try:
        lines, error = _check_editable(cur, store_id, order_id)
        if error:
            return jsonify(error=error), 409 if lines else 404
        cur.execute("""SELECT week_id, live_id, sku, remark, round_no, seq FROM sku_recording
                       WHERE recording_id = %s AND store_id = %s AND tk_order_id = %s""",
                    (recording_id, store_id, order_id))
        old = cur.fetchone()
        if not old:
            return jsonify(error='This scan is not confirmed to this order.'), 404
        if old['sku'] == sku:
            return jsonify(ok=True, message='No changes')
        cur.execute('INSERT IGNORE INTO book_sku (isbn) VALUES (%s)', (sku,))
        cur.execute('UPDATE sku_recording SET sku = %s WHERE recording_id = %s', (sku, recording_id))
        remark = str(old.get('remark') or '').strip()
        write_recording_log(
            cursor=cur, week_id=old['week_id'], store_id=store_id, live_id=old['live_id'],
            action_type='UPDATE', operator_user_id=current_user.id,
            changes=[{'recording_id': recording_id, 'change_type': 'UPDATE',
                      'old_sku': old['sku'], 'new_sku': sku, 'old_remark': remark, 'new_remark': remark,
                      'round_no': old.get('round_no'), 'seq': old.get('seq'),
                      'source': f'Orders Edit SKU ({order_id})'}])
        conn.commit()
        return jsonify(ok=True)
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


@bp.post('/giveaway')
def save_giveaway():
    """Set the book of one giveaway unit (Giveaway Pool rules: active pool book, warning
    when short, locked units cannot change)."""
    try:
        body, store_id, order_id = _body()
        line_item_id = str(body.get('line_item_id') or '').strip()
        unit_no = int(body.get('unit_no'))
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc) or 'unit_no is required.'), 400
    conn = get_db()
    cur = conn.cursor(dictionary=True)
    try:
        lines, error = _check_editable(cur, store_id, order_id)
    finally:
        cur.close()
        conn.close()
    if error:
        return jsonify(error=error), 409 if lines else 404
    try:
        return jsonify(giveaway.set_manual(store_id, order_id, line_item_id, unit_no,
                                           body.get('isbn'), _user(),
                                           confirm_short=bool(body.get('confirm'))))
    except (ValueError, TypeError, giveaway.GiveawayError) as exc:
        return jsonify(error=str(exc)), 400
