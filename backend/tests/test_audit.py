"""Tests for scripts/audit.py: the checks must be right, or they cry wolf."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'audit.py'


def _load():
    spec = importlib.util.spec_from_file_location('tgcopy_audit', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _drift_db(rows):
    db = sqlite3.connect(':memory:')
    db.execute('create table deliveries (id integer primary key, thread_json text, down_bytes integer, status text, sent_at text)')
    db.executemany('insert into deliveries values (?, ?, ?, ?, ?)', rows)
    return db


def test_a_thread_budget_that_lags_the_bytes_moved_is_flagged():
    audit = _load()
    db = _drift_db([
        (1, json.dumps({'bytes': 10_000_000}), 10_500_000, 'sent', '2026-10-31 10:00:00'),
        (2, json.dumps({'bytes': 10_000_000}), 13_000_000, 'sent', '2026-10-31 11:00:00'),
        (3, json.dumps({'bytes': 10_000_000}), 30_000_000, 'sent', '2026-10-30 11:00:00'),
        (4, json.dumps({'bytes': 10_000_000}), 30_000_000, 'sending', '2026-10-31 11:00:00'),
    ])
    assert audit._thread_drift(db) == 1


def test_a_log_with_an_error_fails_the_check(tmp_path):
    audit = _load()
    log = tmp_path / 'tgcopy.log'
    log.write_text(
        '2026-10-31 10:00:00,001 INFO     app.x: hello\n'
        '2026-10-31 10:00:01,002 ERROR    app.x: boom\n'
        'Traceback (most recent call last):\n'
        '2026-10-31 10:00:02,003 INFO     app.x: after\n',
        encoding='utf-8',
    )
    report = audit.Report()
    audit.log_checks(report, log, 24.0, datetime(2026, 10, 31, 12, 0, 0))
    row = next(item for item in report.rows if item['check'] == 'errors in the log')
    assert row['ok'] is False
    assert row['value'] == '2 in 24h'


def test_an_error_outside_the_window_is_not_counted(tmp_path):
    audit = _load()
    log = tmp_path / 'tgcopy.log'
    log.write_text('2026-10-29 10:00:01,002 ERROR    app.x: old\n', encoding='utf-8')
    report = audit.Report()
    audit.log_checks(report, log, 6.0, datetime(2026, 10, 31, 12, 0, 0))
    row = next(item for item in report.rows if item['check'] == 'errors in the log')
    assert row['ok'] is True
    assert row['value'] == '0 in 6h'


async def test_a_fresh_instance_passes_every_check(db, settings, capsys):
    audit = _load()
    code = audit.main(['--data', str(settings.data_dir)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert '0 failed' in out


async def test_a_missing_database_is_a_usage_error(tmp_path, capsys):
    audit = _load()
    assert audit.main(['--data', str(tmp_path)]) == 2

def _store(tmp_path, rows):
    db = sqlite3.connect(':memory:')
    db.execute('create table rss_media (sha1 text, ext text)')
    db.executemany('insert into rss_media values (?, ?)', rows)
    return db


def test_an_rss_row_whose_object_is_gone_fails_the_check(tmp_path):
    audit = _load()
    digest = 'a' * 40
    root = tmp_path / 'rss' / 'objects' / 'aa'
    root.mkdir(parents=True)
    (root / ('%s.jpg' % digest)).write_bytes(b'x')
    report = audit.Report()
    audit.rss_object_checks(_store(tmp_path, [(digest, 'jpg')]), report, tmp_path)
    assert all(row['ok'] for row in report.rows)

    (root / ('%s.jpg' % digest)).unlink()
    report = audit.Report()
    audit.rss_object_checks(_store(tmp_path, [(digest, 'jpg')]), report, tmp_path)
    row = next(item for item in report.rows if item['check'] == 'rss rows whose file is gone')
    assert row['ok'] is False and row['value'] == 1


def test_an_old_object_nothing_points_at_fails_the_check(tmp_path):
    audit = _load()
    folder = tmp_path / 'rss' / 'objects' / 'bb'
    folder.mkdir(parents=True)
    orphan = folder / ('%s.jpg' % ('b' * 40))
    orphan.write_bytes(b'x')
    fresh = folder / ('%s.jpg' % ('c' * 40))
    fresh.write_bytes(b'x')
    old = time.time() - audit.RSS_GRACE - 60
    os.utime(orphan, (old, old))

    report = audit.Report()
    audit.rss_object_checks(_store(tmp_path, []), report, tmp_path)
    row = next(item for item in report.rows if item['check'] == 'rss objects nothing points at')
    # The fresh one may still be inside the transaction that will reference it.
    assert row['value'] == 1


def _ledger_db(deliveries=(), destinations=(), routes=()):
    db = sqlite3.connect(':memory:')
    db.execute('create table routes (id integer primary key, account_id integer, destination_id integer, enabled integer)')
    db.execute('create table destinations (id integer primary key, account_id integer, channel_id integer, last_audit_at text, audit_json text)')
    db.execute(
        'create table deliveries (id integer primary key, route_id integer, status text, '
        'dst_channel_id integer, dst_msg_ids text, sent_at text)'
    )
    db.executemany('insert into routes values (?, ?, ?, ?)', routes)
    db.executemany('insert into destinations values (?, ?, ?, ?, ?)', destinations)
    db.executemany('insert into deliveries values (?, ?, ?, ?, ?, ?)', deliveries)
    return db


def test_a_sent_row_without_a_message_id_is_flagged():
    audit = _load()
    db = _ledger_db(deliveries=[
        (1, 1, 'sent', 555, None, '2026-10-31 10:00:00'),
        (2, 1, 'sent', 555, '[]', '2026-10-31 10:05:00'),
        (3, 1, 'sent', 555, '[41]', '2026-10-31 10:06:00'),
        # Before the cutover the ledger was written at the end of a thread.
        (4, 1, 'sent', 555, None, '2026-10-20 10:00:00'),
    ])
    assert audit._sent_without_ledger(db) == 2


def test_a_ledger_that_is_not_ids_is_flagged():
    audit = _load()
    db = _ledger_db(deliveries=[
        (1, 1, 'sent', 555, '{"a": 1}', '2026-10-31 10:00:00'),
        (2, 1, 'sent', 555, '[0]', '2026-10-31 10:00:01'),
        (3, 1, 'sent', 555, '["x"]', '2026-10-31 10:00:02'),
        (4, 1, 'sent', 555, '[true]', '2026-10-31 10:00:03'),
        (5, 1, 'sent', 555, '[12, 13]', '2026-10-31 10:00:04'),
    ])
    assert audit._bad_ledgers(db) == 4


def test_a_row_sent_to_a_channel_the_account_does_not_own_is_flagged():
    audit = _load()
    db = _ledger_db(
        routes=[(1, 1, 10, 1), (2, 2, 20, 1)],
        destinations=[(10, 1, 555, None, None), (20, 2, 777, None, None)],
        deliveries=[
            (1, 1, 'sent', 555, '[41]', '2026-10-31 10:00:00'),
            (2, 2, 'sent', 777, '[42]', '2026-10-31 10:00:01'),
            # The rule was moved to another channel and the row kept the old id.
            (3, 1, 'sent', 999, '[43]', '2026-10-31 10:00:02'),
        ],
    )
    assert audit._stray_channels(db) == 1


def test_a_destination_sending_for_hours_without_an_audit_is_flagged():
    audit = _load()
    # The column holds naive UTC; the container's clock is Asia/Shanghai.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    old = (now - timedelta(hours=10)).strftime('%Y-%m-%d %H:%M:%S')
    fresh = (now - timedelta(minutes=5)).strftime('%Y-%m-%d %H:%M:%S')
    db = _ledger_db(
        routes=[(1, 1, 10, 1), (2, 1, 20, 1)],
        destinations=[(10, 1, 555, None, None), (20, 1, 777, fresh, None)],
        deliveries=[
            (1, 1, 'sent', 555, '[41]', old),
            (2, 2, 'sent', 777, '[42]', old),
        ],
    )
    assert audit._stale_audits(db, audit.AUDIT_STALE_HOURS) == 1


def test_an_audit_that_found_messages_gone_is_flagged():
    audit = _load()
    db = _ledger_db(
        destinations=[
            (10, 1, 555, '2026-10-31 12:00:00', json.dumps({'missing_count': 2, 'foreign_count': 0})),
            (20, 1, 777, '2026-10-31 12:00:00', json.dumps({'missing_count': 0})),
        ],
    )
    assert audit._lost_messages(db) == 1



def _queue_db(deliveries=(), routes=(), accounts=()):
    db = sqlite3.connect(':memory:')
    db.execute('create table accounts (id integer primary key, status text, flood_until text)')
    db.execute('create table routes (id integer primary key, account_id integer, enabled integer)')
    db.execute(
        'create table deliveries (id integer primary key, route_id integer, status text, '
        'origin text, received_at text, next_attempt_at text)'
    )
    db.executemany('insert into accounts values (?, ?, ?)', accounts)
    db.executemany('insert into routes values (?, ?, ?)', routes)
    db.executemany('insert into deliveries values (?, ?, ?, ?, ?, ?)', deliveries)
    return db


def test_a_due_row_nobody_works_on_is_flagged():
    audit = _load()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    old = (now - timedelta(hours=5)).strftime('%Y-%m-%d %H:%M:%S')
    fresh = (now - timedelta(minutes=10)).strftime('%Y-%m-%d %H:%M:%S')
    soon = (now + timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M:%S')
    flood = (now + timedelta(minutes=20)).strftime('%Y-%m-%d %H:%M:%S')
    db = _queue_db(
        accounts=[(1, 'online', None), (2, 'online', flood), (3, 'offline', None)],
        routes=[(1, 1, 1), (2, 2, 1), (3, 3, 1), (4, 1, 0)],
        deliveries=[
            (1, 1, 'pending', 'live', old, None),        # the stall
            (2, 1, 'pending', 'live', fresh, None),      # only ten minutes old
            (3, 1, 'pending', 'backfill', old, None),    # starved on purpose
            (4, 2, 'pending', 'live', old, None),        # its account is flooded
            (5, 3, 'pending', 'live', old, None),        # its account is offline
            (6, 4, 'pending', 'live', old, None),        # its rule is off
            (7, 1, 'pending', 'live', old, soon),        # in its own back-off
            (8, 1, 'sending', 'live', old, None),        # not pending
        ],
    )
    assert audit._stalled_rows(db) == 1
