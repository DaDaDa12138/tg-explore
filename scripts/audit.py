#!/usr/bin/env python3
"""Read-only audit of a running tg-copy instance.

Two things are looked at: the invariants the database is supposed to hold, and the
log file the app writes under {DATA_DIR}/logs. Nothing here writes, so it is safe to
run against a live container:

    docker exec -i tg-copy python - < scripts/audit.py
    .venv/bin/python scripts/audit.py --data ./data

Exit code is 1 when a check fails, so a cron entry can keep a trail without anyone
reading the output first. --json prints the same report as data.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

STAMP = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3} ')
# A file younger than this may still be inside the transaction that will reference it.
RSS_GRACE = 3600.0
DRIFT_TOLERANCE = 1024 * 1024
# Two checks below judge rows written by the current code only. The ledger was
# written at the end of a thread and the byte budget ignored failed attempts until
# 2026-10-31; rows older than that are history and would cry wolf forever.
CUTOVER = '2026-10-31'
# The audit loop runs every hour, so a destination that has been receiving for six
# hours without one means the loop is not running, not that the channel is quiet.
AUDIT_STALE_HOURS = 6.0


class Report:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def add(self, name: str, ok: bool, value: object, detail: str = '') -> None:
        self.rows.append({'check': name, 'ok': bool(ok), 'value': value, 'detail': detail})

    def failed(self) -> list[dict]:
        return [row for row in self.rows if not row['ok']]

    def render(self) -> str:
        if not self.rows:
            return ''
        width = max(len(row['check']) for row in self.rows)
        lines = []
        for row in self.rows:
            line = '%s %-*s  %s' % ('ok  ' if row['ok'] else 'FAIL', width, row['check'], row['value'])
            if row['detail']:
                line += '  (%s)' % row['detail']
            lines.append(line)
        return '\n'.join(lines)


def _utcnow() -> datetime:
    """The database stores naive UTC, so comparisons against it must not use local time."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _count(db: sqlite3.Connection, sql: str, *args: object) -> int:
    row = db.execute(sql, args).fetchone()
    return int((row or [0])[0] or 0)


def _thread_drift(db: sqlite3.Connection) -> int:
    bad = 0
    query = (
        'select id, thread_json, down_bytes from deliveries '
        "where thread_json is not null and down_bytes > 0 and status != 'sending' "
        'and sent_at >= ?'
    )
    for _row_id, raw, moved in db.execute(query, (CUTOVER,)):
        try:
            data = json.loads(raw or '{}')
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get('bytes') is None:
            continue
        if int(moved or 0) - int(data['bytes']) > DRIFT_TOLERANCE:
            bad += 1
    return bad


def _sent_without_ledger(db: sqlite3.Connection) -> int:
    """Every sent row should carry the id it landed as; the reconcile reads them."""
    return _count(
        db,
        "select count(*) from deliveries where status = 'sent' "
        "and (dst_msg_ids is null or dst_msg_ids = '[]') and sent_at >= ?",
        CUTOVER,
    )


def _bad_ledgers(db: sqlite3.Connection) -> int:
    """A ledger that is not a list of positive ids would confuse the reconcile."""
    bad = 0
    query = (
        "select dst_msg_ids from deliveries where status = 'sent' "
        "and dst_msg_ids is not null and dst_msg_ids != '[]' and sent_at >= ?"
    )
    for (raw,) in db.execute(query, (CUTOVER,)):
        try:
            data = json.loads(raw)
        except ValueError:
            bad += 1
            continue
        if not isinstance(data, list) or not data:
            bad += 1
            continue
        if any(not isinstance(item, int) or isinstance(item, bool) or item <= 0 for item in data):
            bad += 1
    return bad


def _stray_channels(db: sqlite3.Connection) -> int:
    """A row sent after the cutover must point at a channel one of this account owns."""
    # A row has no account of its own: it inherits one from its rule.
    return _count(
        db,
        "select count(*) from deliveries d join routes r on r.id = d.route_id "
        "where d.status = 'sent' and d.sent_at >= ? "
        'and not exists (select 1 from destinations x where x.account_id = r.account_id '
        'and x.channel_id = d.dst_channel_id)',
        CUTOVER,
    )


def _stale_audits(db: sqlite3.Connection, hours: float) -> int:
    """Sending to a channel for hours without auditing it means the loop is dead."""
    cutoff = (_utcnow() - timedelta(hours=hours)).strftime('%Y-%m-%d %H:%M:%S')
    return _count(
        db,
        'select count(*) from (select d.id from destinations d '
        'join routes r on r.destination_id = d.id and r.enabled = 1 '
        "where coalesce(d.last_audit_at, '') < ? and exists ("
        'select 1 from deliveries x where x.dst_channel_id = d.channel_id '
        "and x.status = 'sent' and x.sent_at < ?) group by d.id)",
        cutoff,
        cutoff,
    )


def _lost_messages(db: sqlite3.Connection) -> int:
    """An audit that found recorded ids missing from the channel is a loss, not noise."""
    lost = 0
    for (raw,) in db.execute('select audit_json from destinations where audit_json is not null'):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict) and int(data.get('missing_count') or 0) > 0:
            lost += 1
    return lost


def _stalled_rows(db: sqlite3.Connection) -> int:
    """Pending, due, its rule on, its account online, and still there two hours later.

    The line below reports the queue as information because a long thread legitimately
    holds the head; this one fails, because every reason a due row waits for hours is
    either a bug or a rule parked without a word. A row in its own back-off is not due,
    and neither is one behind a flood window or a backfill (starved on purpose).
    """
    return _count(
        db,
        "select count(*) from deliveries d "
        "join routes r on r.id = d.route_id "
        "join accounts a on a.id = r.account_id "
        "where d.status = 'pending' and r.enabled = 1 and a.status = 'online' "
        "and coalesce(d.origin, 'live') != 'backfill' "
        "and coalesce(d.next_attempt_at, d.received_at) <= datetime('now') "
        "and d.received_at <= datetime('now', '-2 hours') "
        "and coalesce(a.flood_until, '') <= datetime('now')"
    )


def database_checks(db: sqlite3.Connection, report: Report) -> None:
    stuck = _count(
        db,
        "select count(*) from deliveries where status = 'sending' "
        "and updated_at < datetime('now', '-30 minutes')",
    )
    report.add('sending for over 30 minutes', stuck == 0, stuck)

    ahead = _count(
        db,
        "select count(*) from deliveries where status = 'pending' "
        "and next_attempt_at > datetime('now', '+2 hours')",
    )
    report.add('pending scheduled over 2 hours out', ahead == 0, ahead)

    twice = _count(
        db,
        'select count(*) from (select 1 from deliveries where status = '
        "'sent' group by route_id, src_channel_id, src_msg_id having count(*) > 1)",
    )
    report.add('the same message sent twice', twice == 0, twice)

    orphan = _count(
        db,
        'select count(*) from deliveries d left join routes r on r.id = d.route_id '
        'where r.id is null',
    )
    report.add('delivery rows without a rule', orphan == 0, orphan)

    negative = _count(
        db,
        'select count(*) from traffic_buckets where down_bytes < 0 or up_bytes < 0',
    )
    report.add('negative traffic buckets', negative == 0, negative)

    items = _count(
        db,
        'select count(*) from rss_items i left join rss_feeds f on f.id = i.feed_id '
        'where f.id is null',
    )
    report.add('rss items without a feed', items == 0, items)

    media = _count(
        db,
        'select count(*) from rss_media m left join rss_feeds f on f.id = m.feed_id '
        'where f.id is null',
    )
    report.add('rss media rows without a feed', media == 0, media)

    empty = _count(
        db,
        'select count(*) from rss_feeds f where f.enabled = 1 and not exists ('
        'select 1 from rss_feed_sources s where s.feed_id = f.id)',
    )
    report.add('enabled feeds with no channels', empty == 0, empty)

    # A thread used to be the only kind of row whose ledger anyone checked, but the
    # reconcile holds the channel against every sent row, not just threads.
    bare = _sent_without_ledger(db)
    report.add('sent rows without a message id', bare == 0, bare, 'since %s' % CUTOVER)

    bad_ids = _bad_ledgers(db)
    report.add('ledgers that are not message ids', bad_ids == 0, bad_ids, 'since %s' % CUTOVER)

    stray = _stray_channels(db)
    report.add('sent rows on a channel the account does not own', stray == 0, stray, 'since %s' % CUTOVER)

    drift = _thread_drift(db)
    report.add('thread budget under the bytes moved', drift == 0, drift, 'rows off by over 1 MB')

    stale = _stale_audits(db, AUDIT_STALE_HOURS)
    report.add(
        'destinations sending for hours without an audit',
        stale == 0,
        stale,
        'over %gh' % AUDIT_STALE_HOURS,
    )

    lost = _lost_messages(db)
    report.add('audits that found messages gone', lost == 0, lost)

    cross = _count(
        db,
        'select count(*) from routes r join sources s on s.id = r.source_id '
        'join destinations d on d.id = r.destination_id '
        'where s.account_id != r.account_id or d.account_id != r.account_id',
    )
    report.add('rules crossing accounts', cross == 0, cross)

    cross_folder = _count(
        db,
        'select count(*) from routes r join folders f on f.id = r.folder_id '
        'where f.account_id != r.account_id',
    )
    report.add('rules on another account folder', cross_folder == 0, cross_folder)

    stalled = _stalled_rows(db)
    report.add('due rows nobody is working on', stalled == 0, stalled, 'pending over 2 h')

    waiting = _count(db, "select count(*) from deliveries where status = 'pending'")
    oldest = db.execute(
        "select cast(strftime('%s', 'now') - strftime('%s', min(received_at)) as integer) "
        "from deliveries where status = 'pending'"
    ).fetchone()[0]
    report.add('queue waiting', True, '%d row(s)' % waiting, 'oldest %s s' % (oldest or 0))

    accounts = db.execute('select id, status, paused from accounts order by id').fetchall()
    report.add(
        'accounts',
        True,
        ', '.join('%s:%s%s' % (row[0], row[1], ' (paused)' if row[2] else '') for row in accounts),
    )


def rss_object_checks(db: sqlite3.Connection, report: Report, data: Path) -> None:
    """The store is content addressed, so the database and the disk can drift apart."""
    rows = db.execute('select sha1, ext from rss_media').fetchall()
    root = data / 'rss' / 'objects'
    if not root.is_dir():
        report.add('rss objects on disk', True, 'no store yet')
        return
    missing = 0
    for sha1, ext in rows:
        if not (root / str(sha1)[:2] / ('%s.%s' % (sha1, ext))).is_file():
            missing += 1
    report.add('rss rows whose file is gone', missing == 0, missing, 'of %d row(s)' % len(rows))

    known = {str(sha1) for sha1, _ext in rows}
    cutoff = time.time() - RSS_GRACE
    orphans = 0
    for folder in root.iterdir():
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            digest = path.name.split('.')[0]
            if len(digest) != 40 or digest in known:
                continue
            try:
                if path.stat().st_mtime > cutoff:
                    continue
            except OSError:
                continue
            orphans += 1
    report.add('rss objects nothing points at', orphans == 0, orphans, 'older than 1 h')


def log_checks(report: Report, path: Path, hours: float, now: datetime) -> None:
    if not path.exists():
        report.add('log file', True, 'missing', 'nothing written yet')
        return
    cutoff = now - timedelta(hours=max(0.0, hours))
    errors = 0
    warnings = 0
    floods = 0
    first_error = ''
    stamp = now
    with path.open('r', encoding='utf-8', errors='replace') as handle:
        for line in handle:
            match = STAMP.match(line)
            if match:
                try:
                    stamp = datetime.strptime(match.group(1), '%Y-%m-%d %H:%M:%S')
                except ValueError:
                    pass
            if stamp < cutoff:
                continue
            if ' ERROR ' in line or line.startswith('Traceback'):
                errors += 1
                if not first_error:
                    first_error = line.strip()[:120]
            if ' WARNING ' in line:
                warnings += 1
            if 'FloodWait' in line or 'A wait of' in line:
                floods += 1
    size = path.stat().st_size
    report.add(
        'errors in the log',
        errors == 0,
        '%d in %gh' % (errors, hours),
        first_error or ('%s, %.1f KB' % (path.name, size / 1024.0)),
    )
    report.add('warnings in the log', True, '%d in %gh' % (warnings, hours))
    report.add('flood waits in the log', True, '%d in %gh' % (floods, hours))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Read-only audit of a tg-copy instance.')
    parser.add_argument('--data', default=os.environ.get('DATA_DIR', './data'))
    parser.add_argument('--db', default=None, help='database file (default: DATA_DIR/tgcopy.db)')
    parser.add_argument('--hours', type=float, default=24.0, help='how far back the log is read')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)

    data = Path(args.data)
    db_path = Path(args.db) if args.db else data / 'tgcopy.db'
    if not db_path.exists():
        print('no database at %s' % db_path, file=sys.stderr)
        return 2

    now = datetime.now()
    report = Report()
    db = sqlite3.connect('file:%s?mode=ro' % db_path, uri=True)
    try:
        database_checks(db, report)
        rss_object_checks(db, report, data)
    finally:
        db.close()
    log_checks(report, data / 'logs' / 'tgcopy.log', args.hours, now)

    if args.json:
        print(json.dumps({'checks': report.rows, 'failed': len(report.failed())}, ensure_ascii=False, indent=2))
    else:
        print(report.render())
        print()
        print('%d check(s), %d failed' % (len(report.rows), len(report.failed())))
    return 1 if report.failed() else 0


if __name__ == '__main__':
    raise SystemExit(main())