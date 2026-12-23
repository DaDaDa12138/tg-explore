#!/usr/bin/env python3
"""Query-plan and timing probe for the 066 identity inventory classification.

Seeds a throwaway SQLite database (20,000 files / 21,000 parts), prints
EXPLAIN QUERY PLAN for the classification statement and the wall time of one
classification pass.  No production data or service is touched.
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from sqlalchemy import create_engine, insert  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Base, Library, LibraryFile, LibraryPart  # noqa: E402
from app.library.identity_inventory import classified_select  # noqa: E402

CHANNEL = 777001
ACCOUNT = 1
FILES = 20000


def seed(engine) -> None:
    Base.metadata.create_all(engine)
    created = datetime(2026, 1, 1)
    files = []
    for fid in range(1, FILES + 1):
        two = fid <= 1000
        files.append(
            {
                "id": fid,
                "library_id": 1,
                "rel_path": f"dir/f{fid}.bin",
                "name": f"f{fid}.bin",
                "size": 20 if two else 10,
                "part_count": 2 if two else 1,
                "version_uuid": "v" if two or fid % 2 == 0 else "",
                "status": "done",
                "created_at": created,
                "updated_at": created,
            }
        )
    parts = []
    for fid in range(1, FILES + 1):
        two = fid <= 1000
        for idx in range(2 if two else 1):
            parts.append(
                {
                    "file_id": fid,
                    "version_uuid": "v" if two or fid % 2 == 0 else "",
                    "idx": idx,
                    "offset": idx * 10,
                    "length": 10,
                    "message_id": 900000 + fid * 2 + idx,
                    "channel_id": CHANNEL,
                    "document_id": 800000 + fid * 2 + idx,
                    "document_size": 10,
                    "remote_account_id": ACCOUNT,
                    "send_random_id": -(fid * 2 + idx + 1),
                    "status": "verified",
                    "send_state": "sent",
                    "created_at": created,
                    "updated_at": created,
                }
            )
    with Session(engine) as session:
        session.add(Library(id=1, name="plan", account_id=ACCOUNT, channel_id=CHANNEL, root="/tmp/plan"))
        session.flush()
        session.execute(insert(LibraryFile), files)
        session.execute(insert(LibraryPart), parts)
        session.commit()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / ".tmp" / "identity-inventory-plan.sqlite"))
    args = parser.parse_args()
    path = Path(args.db)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    engine = create_engine(f"sqlite:///{path}", future=True)
    t0 = time.perf_counter()
    seed(engine)
    print(f"seed: {FILES} files / 21000 parts in {time.perf_counter() - t0:.2f}s")
    statement = classified_select(1, CHANNEL, ACCOUNT)
    statement = statement.order_by(statement.selected_columns[0])
    compiled = statement.compile(engine, compile_kwargs={"literal_binds": True})
    with engine.connect() as conn:
        plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + str(compiled)).fetchall()
        for row in plan:
            print("plan:", row[-1])
        t0 = time.perf_counter()
        rows = conn.exec_driver_sql(str(compiled)).fetchall()
        elapsed = time.perf_counter() - t0
    print(f"classified {len(rows)} files in {elapsed * 1000:.1f} ms")
    reasons: dict[str, int] = {}
    for row in rows:
        reason = str(row[-1])
        reasons[reason] = reasons.get(reason, 0) + 1
    for reason, count in sorted(reasons.items(), key=lambda item: (-item[1], item[0])):
        print(f"  {reason}: {count}")
    path.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
