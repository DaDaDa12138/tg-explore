"""Reconcile a destination channel against the rows that claim to have written to it.

The project is the only writer of its destinations, so two discrepancies are worth
reporting:

* a row claims a message id the channel no longer holds — the message was deleted,
  or the send never really landed;
* the channel holds a message that appeared since the previous audit and no row
  claims — a delivery that went out but was never recorded (a crash between the
  send and the commit).

Ids below the oldest message the scan could read cannot be judged, and everything
that was already in the channel at the first audit is history, not evidence: hence
the baseline id, which is only ever written once.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from telethon import types

from app.db.models import Delivery
from app.db.session import Database
from app.utils import now, utc_iso

log = logging.getLogger(__name__)

#: Messages read per audit. One request, and enough to cover a busy hour.
AUDIT_SCAN = 100
#: Ids kept in the stored payload; the counts always carry the full number.
KEEP_IDS = 40


async def _recorded(db: Database, channel_id: int) -> set[int]:
    """Every destination message id a row claims for this channel."""
    # No date window on purpose: the ledger is the authority, not recency. Dropping
    # a claim because it is a week old used to turn every quiet channel into a wall
    # of false unrecorded findings, since a message can sit in the newest hundred
    # for far longer than a week.
    #
    # No status filter either: the ids are written the moment a batch lands, so a
    # thread that is still sending already knows what it put in the channel. Asking
    # for sent rows only made a restart's resumed rows (back to pending) look like
    # seventeen messages nobody recorded.
    async with db.read() as session:
        rows = await session.execute(
            select(Delivery.dst_msg_ids).where(
                Delivery.dst_channel_id == int(channel_id),
                Delivery.dst_msg_ids.is_not(None),
            )
        )
        out: set[int] = set()
        for (ids,) in rows.all():
            for value in ids or ():
                try:
                    out.add(int(value))
                except (TypeError, ValueError):
                    continue
        return out


async def audit(
    client,
    db: Database,
    channel_id: int,
    previous: dict[str, Any] | None = None,
    *,
    scan: int = AUDIT_SCAN,
    busy: bool = False,
) -> dict[str, Any]:
    """Read the channel's newest messages and compare them with the ledger.

    `busy` says a delivery to this channel is in flight right now. Message ids reach
    the row when a part settles, so the newest messages of a channel being written to
    are the ones the ledger cannot know about yet: with `busy`, everything above the
    highest id the ledger holds is treated as on its way out instead of unrecorded.
    """
    peer = await client.get_entity(types.PeerChannel(int(channel_id)))
    messages = await client.get_messages(peer, limit=max(1, int(scan)))
    seen = sorted({int(m.id) for m in messages or () if m is not None})
    oldest = seen[0] if seen else 0
    newest = seen[-1] if seen else 0
    baseline = int((previous or {}).get("baseline") or 0)
    if not baseline:
        # First audit: everything already in the channel is history. Only what
        # appears from now on can be called unrecorded.
        baseline = newest
    recorded = await _recorded(db, channel_id)
    inside = set(seen)
    # A row that claims an id the channel does not hold is either a message that was
    # deleted or one that never landed. There is no upper bound: a deleted *last*
    # message is exactly the case a newest-first scan can never see, and no id above
    # the head can be a false alarm (the channel would have to hold it).
    missing = sorted(i for i in recorded if i >= oldest and i not in inside) if seen else []
    # Only what appeared since the previous audit can be called unrecorded: anything
    # older is either history from before the first audit (baseline) or already
    # reported, and repeating it every hour would be noise instead of a finding.
    floor = max(int((previous or {}).get("newest") or 0), baseline)
    # While a send is in flight, ids reach the channel before they reach the row, and
    # concurrent sends interleave: a part of one thread can sit below ids another
    # thread already recorded. No ceiling can separate "still on its way out" from
    # "lost", so the comparison says nothing about unrecorded messages this round
    # (the next idle pass does). Deleted messages are unaffected: a recorded id that
    # is gone is gone whether or not something is being sent.
    foreign = (
        []
        if busy
        else sorted(i for i in seen if i > floor and i not in recorded)
    )
    result: dict[str, Any] = {
        "at": utc_iso(now()),
        "scanned": len(seen),
        "oldest": oldest,
        "newest": newest,
        "baseline": baseline,
        "missing": missing[:KEEP_IDS],
        "missing_count": len(missing),
        "foreign": foreign[:KEEP_IDS],
        "foreign_count": len(foreign),
        "busy": bool(busy),
    }
    return result


def note(destination_id: int, title: str, result: dict[str, Any]) -> None:
    """Log a discrepancy; a clean audit is not worth a line."""
    if result["missing_count"] or result["foreign_count"]:
        log.warning(
            "destination %s (%s) does not match the ledger: %s missing, %s unrecorded",
            destination_id,
            title,
            result["missing_count"],
            result["foreign_count"],
        )