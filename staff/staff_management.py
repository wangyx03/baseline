"""Staff Management: the staff table and their LIVE roles (staff_live_roles).

Staff are never deleted (schedules / availability keep pointing at them): turn
Active off instead. Roles are the staff_live_roles rows: ticking Creator / Operator
adds the row, unticking removes it.

Access: MODULE_STAFF_MANAGEMENT (13). Add the module once:
    INSERT INTO modules (module_id, module_name, is_active) VALUES (13, 'Staff Management', TRUE);
"""
from decimal import Decimal, InvalidOperation

from flask import Blueprint, jsonify, render_template, request

from db import get_db
from permissions.permissions import MODULE_STAFF_MANAGEMENT, module_required

staff_management_bp = Blueprint('staff_management', __name__, template_folder='templates')

ROLES = ('creator', 'operator')          # enum of staff_live_roles.role_type
NAME_MAX = 100
HOUR_LIMIT_MAX = Decimal('24')


@staff_management_bp.before_request
@module_required(MODULE_STAFF_MANAGEMENT)
def require_access():
    pass


def _clean(body):
    """(values, error) from a create / update body: name, daily_hour_limit, active, guest, roles."""
    name = str(body.get('name') or '').strip()
    if not name:
        return None, 'Name is required.'
    if len(name) > NAME_MAX:
        return None, f'Name is longer than {NAME_MAX} characters.'
    try:
        limit = Decimal(str(body.get('daily_hour_limit', '6.0')).strip() or '6.0').quantize(Decimal('0.1'))
    except InvalidOperation:
        return None, 'Daily hour limit must be a number.'
    if limit <= 0 or limit > HOUR_LIMIT_MAX:
        return None, 'Daily hour limit must be more than 0 and at most 24.'
    roles = body.get('roles') if isinstance(body.get('roles'), list) else []
    return {'name': name, 'daily_hour_limit': limit,
            'active': 1 if body.get('active', True) else 0,
            'guest': 1 if body.get('guest') else 0,
            'roles': [r for r in ROLES if r in roles]}, None


def _set_roles(cur, staff_id, roles):
    if roles:
        cur.execute(f"DELETE FROM staff_live_roles WHERE staff_id = %s AND role_type NOT IN ({','.join(['%s'] * len(roles))})",
                    [staff_id] + roles)
    else:
        cur.execute('DELETE FROM staff_live_roles WHERE staff_id = %s', (staff_id,))
    for role in roles:
        cur.execute('INSERT IGNORE INTO staff_live_roles (staff_id, role_type) VALUES (%s, %s)', (staff_id, role))


def _name_taken(cur, name, staff_id=None):
    cur.execute('SELECT staff_id FROM staff WHERE LOWER(TRIM(name)) = LOWER(%s)'
                + (' AND staff_id <> %s' if staff_id else '') + ' LIMIT 1',
                (name, staff_id) if staff_id else (name,))
    return cur.fetchone() is not None


@staff_management_bp.route('/staff-management')
def staff_management_page():
    conn = get_db()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT s.staff_id, s.name, s.daily_hour_limit, s.active, s.guest,
                   MAX(r.role_type = 'creator') AS creator, MAX(r.role_type = 'operator') AS operator
            FROM staff s LEFT JOIN staff_live_roles r ON r.staff_id = s.staff_id
            GROUP BY s.staff_id, s.name, s.daily_hour_limit, s.active, s.guest
            ORDER BY s.active DESC, s.staff_id""")
        staff = cur.fetchall()
    finally:
        cur.close()
        conn.close()
    for s in staff:
        s['daily_hour_limit'] = str(s['daily_hour_limit'])
        for key in ('active', 'guest', 'creator', 'operator'):
            s[key] = bool(s[key])
    return render_template('staff_management.html', staff=staff, roles=ROLES)


@staff_management_bp.post('/staff-management/api/staff')
def create_staff():
    values, err = _clean(request.get_json(silent=True) or {})
    if err:
        return jsonify(error=err), 400
    conn = get_db()
    cur = conn.cursor()
    try:
        if _name_taken(cur, values['name']):
            return jsonify(error=f"A staff member named {values['name']} already exists."), 409
        cur.execute('INSERT INTO staff (name, daily_hour_limit, active, guest) VALUES (%s, %s, %s, %s)',
                    (values['name'], values['daily_hour_limit'], values['active'], values['guest']))
        staff_id = cur.lastrowid
        _set_roles(cur, staff_id, values['roles'])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()
    return jsonify(ok=True, staff_id=staff_id)


@staff_management_bp.put('/staff-management/api/staff/<int:staff_id>')
def update_staff(staff_id):
    values, err = _clean(request.get_json(silent=True) or {})
    if err:
        return jsonify(error=err), 400
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute('SELECT 1 FROM staff WHERE staff_id = %s', (staff_id,))
        if cur.fetchone() is None:
            return jsonify(error='Staff member not found.'), 404
        if _name_taken(cur, values['name'], staff_id):
            return jsonify(error=f"Another staff member is already named {values['name']}."), 409
        cur.execute('UPDATE staff SET name = %s, daily_hour_limit = %s, active = %s, guest = %s WHERE staff_id = %s',
                    (values['name'], values['daily_hour_limit'], values['active'], values['guest'], staff_id))
        _set_roles(cur, staff_id, values['roles'])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()
    return jsonify(ok=True)
