#!/usr/bin/env python3
"""
DoorDash (DashLink) parcel tracking watcher -> Feishu bot.

Runs on a Windows PC (Task Scheduler, hourly via tracking/run_tracking.bat):
DoorDash blocks requests from the VPS (datacenter IP -> HTTP 403 bot page).

Every run:
  1. read the tracking numbers from tracking/tracking_numbers.txt (one DD... per line)
  2. query DoorDash's event-history endpoint for each one that is not finished yet
  3. compare the latest event with tracking/state.json
  4. post the packages whose status changed to the Feishu bot (one message per run)

The first run only records the current status and posts a short summary.
Delivered / returned parcels are not queried again (they stay in state.json).

.env (project root):
    DD_TRACKING_FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/...

Run by hand (from the baseline root):
    python tracking/dstracking.py              check + notify
    python tracking/dstracking.py --dry-run    check, print, don't notify or save
    python tracking/dstracking.py --csv out.csv   also write a full CSV report

Note: the endpoint is the unauthenticated one DoorDash uses for its tracking page,
not an official API; it can change or be blocked (non-JSON answer = blocked).
"""
import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
BASE_DIR = HERE.parent
load_dotenv(BASE_DIR / '.env')

URL = 'https://openapi.doordash.com/webhooks/drive/geteventhistory/{}'
NUMBERS_FILE = HERE / 'tracking_numbers.txt'
STATE_FILE = HERE / 'state.json'
DELAY_SEC = 1.0                 # between requests
MAX_TRIES = 4                   # per tracking number (429 / network errors)
LINES_PER_MESSAGE = 40          # Feishu text messages are split into chunks of this many lines
ET = ZoneInfo('America/New_York')

EVENT_NAMES = {                 # readable labels; unknown events show their raw name
    'parcel_labeled': '已出面单',
    'parcel_awaiting': '等待揽收',
    'parcel_picked_up': '已揽收',
    'arrived_at_mid_mile_facility': '到达中转站',
    'departed_mid_mile_facility': '离开中转站',
    'arrived_at_last_mile_facility': '到达派送站',
    'out_for_delivery': '派送中',
    'parcel_delivered': '已签收',
    'delivered': '已签收',
    'delivery_attempted': '派送未成功',
    'parcel_returned': '已退回',
}


def label(event):
    return f"{EVENT_NAMES.get(event, event)} ({event})" if event in EVENT_NAMES else event


def is_final(event):
    e = (event or '').lower()
    return e.endswith('delivered') or 'returned' in e or 'return_to_sender' in e


def fetch(session, tn):
    """-> (events list or None, error text)."""
    for attempt in range(MAX_TRIES):
        try:
            r = session.get(URL.format(tn), timeout=15)
        except requests.RequestException as exc:
            err = f'network error ({type(exc).__name__})'
        else:
            if r.status_code == 200:
                try:
                    return r.json().get('eventHistory', []) or [], ''
                except ValueError:
                    return None, 'non-JSON response (blocked?)'
            if r.status_code == 404:
                return None, 'HTTP 404 (unknown tracking number)'
            err = f'HTTP {r.status_code}'
            if r.status_code not in (429, 500, 502, 503, 504):
                return None, err
        time.sleep(min(60, 5 * 2 ** attempt))
    return None, err


def fmt_time(ts):
    try:
        dt = datetime.fromisoformat(ts.replace('Z', '+00:00'))
        return dt.astimezone(ET).strftime('%m-%d %H:%M ET')
    except (AttributeError, ValueError):
        return ts or ''


def location(ev):
    loc = ev.get('event_location') or {}
    return ', '.join(x for x in (loc.get('city_name'), loc.get('state'), loc.get('postal_code')) if x)


def read_numbers():
    if not NUMBERS_FILE.exists():
        sys.exit(f'{NUMBERS_FILE} not found')
    return list(dict.fromkeys(ln.strip() for ln in NUMBERS_FILE.read_text(encoding='utf-8-sig').splitlines()
                              if ln.strip() and not ln.strip().startswith('#')))


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding='utf-8'))
    return None


def save_state(state):
    tmp = STATE_FILE.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, STATE_FILE)


def post_feishu(webhook, lines, title):
    """Send `lines` as one or more text messages (split to stay under Feishu's size limit)."""
    chunks = [lines[i:i + LINES_PER_MESSAGE] for i in range(0, len(lines), LINES_PER_MESSAGE)] or [[]]
    for n, chunk in enumerate(chunks, 1):
        head = title + (f' ({n}/{len(chunks)})' if len(chunks) > 1 else '')
        body = {'msg_type': 'text', 'content': {'text': '\n'.join([head, ''] + chunk)}}
        try:
            r = requests.post(webhook, json=body, timeout=15)
            j = r.json() if r.ok else {}
            ok = r.ok and j.get('code', j.get('StatusCode', 0)) == 0
        except (requests.RequestException, ValueError) as exc:
            print(f'Feishu error: {type(exc).__name__}', flush=True)
            continue
        if not ok:
            print(f'Feishu error: HTTP {r.status_code} {r.text[:200]}', flush=True)
        time.sleep(1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--csv')
    a = ap.parse_args()

    webhook = os.environ.get('DD_TRACKING_FEISHU_WEBHOOK', '').strip()
    if not webhook and not a.dry_run:
        sys.exit('DD_TRACKING_FEISHU_WEBHOOK is not set in .env')

    numbers = read_numbers()
    previous = load_state()
    first_run = previous is None
    state = dict(previous or {})
    session = requests.Session()
    session.headers['User-Agent'] = 'Mozilla/5.0'

    changes, errors, checked = [], [], 0
    report = []
    for i, tn in enumerate(numbers, 1):
        old = state.get(tn) or {}
        if old.get('final'):
            report.append((tn, old, ''))
            continue
        events, err = fetch(session, tn)
        checked += 1
        if events is None:
            errors.append(f'{tn}: {err}')
            report.append((tn, old, err))
            print(f'[{i}/{len(numbers)}] {tn}: {err}', flush=True)
            time.sleep(DELAY_SEC)
            continue
        latest = events[-1] if events else {}
        new = {'event': latest.get('event_name', ''), 'time': latest.get('timestamp', ''),
               'location': location(latest), 'final': is_final(latest.get('event_name')),
               'checked': datetime.now(timezone.utc).isoformat(timespec='seconds')}
        if new['event'] and (new['event'], new['time']) != (old.get('event'), old.get('time')):
            if not first_run:
                before = label(old['event']) if old.get('event') else '（新单号）'
                changes.append(f"{tn}  {before} → {label(new['event'])}  {fmt_time(new['time'])}"
                               + (f"  {new['location']}" if new['location'] else ''))
        state[tn] = new
        report.append((tn, new, ''))
        print(f"[{i}/{len(numbers)}] {tn}: {new['event'] or 'no events'}", flush=True)
        time.sleep(DELAY_SEC)

    now = datetime.now(ET).strftime('%Y-%m-%d %H:%M ET')
    if a.csv:
        with open(a.csv, 'w', newline='', encoding='utf-8') as f:
            w = csv.writer(f)
            w.writerow(['tracking_number', 'latest_event', 'latest_time', 'latest_location', 'error'])
            for tn, s, err in report:
                w.writerow([tn, s.get('event', ''), s.get('time', ''), s.get('location', ''), err])

    if first_run:
        counts = {}
        for tn in numbers:
            ev = (state.get(tn) or {}).get('event') or 'no events'
            counts[ev] = counts.get(ev, 0) + 1
        lines = [f'{label(k)}: {v}' for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]
        if errors:
            lines.append(f'查询失败: {len(errors)}')
        title = f'DoorDash 包裹跟踪已开始（{len(numbers)} 个单号，{now}）\n之后状态有变化才会通知。'
    else:
        lines = changes
        if errors and len(errors) == checked:      # everything failed: endpoint blocked / down
            lines = lines + [f'⚠ 本次 {checked} 个单号全部查询失败：{errors[0]}']
        title = f'DoorDash 包裹状态更新：{len(changes)} 个（{now}）'

    print(f'checked={checked} changed={len(changes)} errors={len(errors)}', flush=True)
    if a.dry_run:
        print('\n'.join([title] + lines))
        return
    save_state(state)
    if first_run or lines:
        post_feishu(webhook, lines, title)


if __name__ == '__main__':
    main()
