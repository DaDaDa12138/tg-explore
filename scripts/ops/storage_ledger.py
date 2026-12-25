#!/usr/bin/env python3
"""Project-owned disk ledger and read-only backup inventory for tg-copy.

Two read-only views used by the host storage maintenance and by operators:

* `collect_ledger` walks every project-owned root (state, backups, cache,
  runtime, logs, thumbs, RSS assets, library metadata, deploy staging, old
  legacy roots, top-level data files) and reports logical vs allocated bytes.
  Hardlinks are counted once across items (shared dev/inode set); symlinks are
  never followed. Items carry a group (managed/business/persistent/
  protected_legacy/unknown) and a category (managed/rebuildable/persistent/
  business/protected_legacy/unknown). The 5 GiB project budget covers every
  measured group including unclassified bytes, because they all occupy the
  same filesystem; library media roots are not measured and are listed as
  unmeasured.
* `inventory_backups` lists every backup-related file with a classification
  (safe managed disposable / protected required / manual pending / unknown).
  It never deletes anything; each item carries the evidence behind its class.

Nothing in this module writes to disk.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = "tgcopy-storage-ledger-2"
INVENTORY_SCHEMA = "tgcopy-backup-inventory-1"
MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024

CLASS_SAFE = "safe_managed_disposable"
CLASS_PROTECTED = "protected_required"
CLASS_MANUAL = "manual_pending"
CLASS_UNKNOWN = "unknown"
CLASSES = (CLASS_SAFE, CLASS_PROTECTED, CLASS_MANUAL, CLASS_UNKNOWN)

BACKUP_SUFFIXES = (
    ".manifest.json",
    ".secret.key",
    ".compose.yml",
    "-wal",
    "-shm",
)


def _iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        text = str(value).strip().replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def scan_tree(
    root: Path,
    *,
    exclude: set[Path] | None = None,
    seen: set[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Logical/allocated size of a directory tree without following symlinks.

    `seen` is a shared dev/inode set so hardlinked files are counted once
    across every item of one ledger pass.
    """
    result: dict[str, Any] = {
        "logical_bytes": 0,
        "allocated_bytes": 0,
        "files": 0,
        "directories": 0,
        "symlinks": 0,
        "hardlinked_files": 0,
        "hardlinked_bytes": 0,
        "sparse_files": 0,
        "complete": True,
        "exists": False,
    }
    root = Path(root)
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        return result
    except OSError:
        result["complete"] = False
        return result
    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
        result["complete"] = False
        return result
    result["exists"] = True
    excluded = {Path(item).absolute() for item in (exclude or set())}
    if seen is None:
        seen = set()
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    if path.absolute() in excluded:
                        continue
                    try:
                        if entry.is_symlink():
                            result["symlinks"] += 1
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            result["directories"] += 1
                            stack.append(path)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        result["complete"] = False
                        continue
                    result["files"] += 1
                    key = (info.st_dev, info.st_ino)
                    if info.st_nlink > 1:
                        if key in seen:
                            result["hardlinked_files"] += 1
                            result["hardlinked_bytes"] += info.st_size
                            continue
                        seen.add(key)
                    result["logical_bytes"] += info.st_size
                    allocated = int(getattr(info, "st_blocks", 0) or 0) * 512
                    result["allocated_bytes"] += allocated
                    if allocated and allocated < info.st_size:
                        result["sparse_files"] += 1
        except OSError:
            result["complete"] = False
    return result


def _item(
    item_id: str,
    label: str,
    group: str,
    path: Path,
    *,
    exclude: set[Path] | None = None,
    kind: str = "directory",
    note: str = "",
    category: str = "managed",
    seen: set[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    if path.is_file() and not path.is_symlink():
        try:
            st = os.lstat(path)
            scan = {
                "logical_bytes": st.st_size,
                "allocated_bytes": int(getattr(st, "st_blocks", 0) or 0) * 512,
                "files": 1,
                "complete": True,
                "exists": True,
                "symlinks": 0,
                "hardlinked_files": 0,
                "hardlinked_bytes": 0,
                "sparse_files": 0,
            }
            if st.st_nlink > 1 and seen is not None:
                key = (st.st_dev, st.st_ino)
                if key in seen:
                    scan["hardlinked_files"] = 1
                    scan["hardlinked_bytes"] = st.st_size
                    scan["logical_bytes"] = 0
                    scan["allocated_bytes"] = 0
                else:
                    seen.add(key)
        except OSError:
            scan = {"logical_bytes": 0, "allocated_bytes": 0, "files": 0, "complete": False, "exists": False}
    else:
        scan = scan_tree(path, exclude=exclude, seen=seen)
    return {
        "id": item_id,
        "label": label,
        "group": group,
        "kind": kind,
        "category": category,
        "state": "present" if scan.get("exists") else "absent",
        "logical_bytes": int(scan.get("logical_bytes") or 0),
        "allocated_bytes": int(scan.get("allocated_bytes") or 0),
        "files": int(scan.get("files") or 0),
        "complete": bool(scan.get("complete", True)),
        "note": note,
    }


def collect_ledger(
    *,
    state_dir: Path,
    data_dir: Path,
    backup_dir: Path,
    compose_dir: Path | None = None,
    legacy_roots: list[Path] | None = None,
    now: datetime | None = None,
    budget_bytes: int = 5 * GIB,
) -> dict[str, Any]:
    """Build the project ownership ledger. Read-only, never raises on I/O."""
    now = now or datetime.now(timezone.utc)
    state_dir = Path(state_dir)
    data_dir = Path(data_dir)
    backup_dir = Path(backup_dir)
    compose_dir = Path(compose_dir) if compose_dir else None
    items: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()

    backup_inside_state = _is_inside(backup_dir, state_dir)
    items.append(
        _item(
            "managed.state",
            "state",
            "managed",
            state_dir,
            exclude={backup_dir} if backup_inside_state else None,
            note="operator state (lock, status, audit, ledger)",
            category="managed",
            seen=seen,
        )
    )
    items.append(
        _item(
            "managed.backups",
            "state/backups",
            "managed",
            backup_dir,
            note="managed restore sets",
            category="managed",
            seen=seen,
        )
    )
    items.append(
        _item(
            "managed.cache",
            "data/cache",
            "managed",
            data_dir / "cache",
            note="app-owned chunk cache; rebuildable and governed by the cache budget",
            category="rebuildable",
            seen=seen,
        )
    )
    items.append(
        _item(
            "managed.thumbs",
            "data/thumbs",
            "managed",
            data_dir / "thumbs",
            note="Telegram thumbnails; rebuildable, pruned by thumb_retention_days",
            category="rebuildable",
            seen=seen,
        )
    )
    items.append(
        _item(
            "managed.runtime",
            "data/runtime",
            "managed",
            data_dir / "runtime",
            note="app runtime staging/status",
            category="managed",
            seen=seen,
        )
    )
    items.append(
        _item(
            "managed.logs",
            "data/logs",
            "managed",
            data_dir / "logs",
            note="app logs (historical deploy logs)",
            category="managed",
            seen=seen,
        )
    )
    app_backup_dir = data_dir / "backups"
    if not _is_inside(app_backup_dir, backup_dir) and app_backup_dir.resolve() != backup_dir.resolve():
        items.append(
            _item(
                "managed.app_backups",
                "data/backups",
                "managed",
                app_backup_dir,
                note="application auto backups",
                category="managed",
                seen=seen,
            )
        )
    items.append(
        _item(
            "managed.library",
            "data/library",
            "persistent",
            data_dir / "library",
            note="library metadata/manifests; library media roots are not measured",
            category="persistent",
            seen=seen,
        )
    )
    items.append(
        _item(
            "managed.rss",
            "data/rss",
            "business",
            data_dir / "rss",
            note="RSS asset store with its own retention cap (rss_original_days / max bytes)",
            category="business",
            seen=seen,
        )
    )

    # Deploy artifacts in the compose directory (temp tarballs, compose .bak).
    if compose_dir is not None and compose_dir.is_dir():
        artifact_bytes = {"logical": 0, "allocated": 0, "files": 0, "complete": True}
        compose_bak = {"logical": 0, "allocated": 0, "files": 0, "complete": True}
        try:
            with os.scandir(compose_dir) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        artifact_bytes["complete"] = False
                        continue
                    name = entry.name
                    target = None
                    if name.endswith((".tar", ".tar.gz", ".tgz", ".tmp")):
                        target = artifact_bytes
                    elif ".bak-" in name or name.endswith(".bak"):
                        target = compose_bak
                    if target is None:
                        continue
                    target["files"] += 1
                    target["logical"] += info.st_size
                    target["allocated"] += int(getattr(info, "st_blocks", 0) or 0) * 512
        except OSError:
            artifact_bytes["complete"] = False
        script_backups = {
            "logical": 0, "allocated": 0, "files": 0, "complete": True, "entries": 0,
        }
        scripts_dir = compose_dir / "scripts"
        try:
            if scripts_dir.is_dir():
                with os.scandir(scripts_dir) as entries:
                    for entry in entries:
                        if not entry.name.startswith(".backup-iter"):
                            continue
                        path = Path(entry.path)
                        if entry.is_symlink():
                            script_backups["complete"] = False
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                scan = scan_tree(path, seen=seen)
                            elif entry.is_file(follow_symlinks=False):
                                info = entry.stat(follow_symlinks=False)
                                scan = {
                                    "logical_bytes": info.st_size,
                                    "allocated_bytes": int(getattr(info, "st_blocks", 0) or 0) * 512,
                                    "files": 1,
                                    "complete": True,
                                }
                            else:
                                continue
                        except OSError:
                            script_backups["complete"] = False
                            continue
                        script_backups["entries"] += 1
                        script_backups["logical"] += int(scan.get("logical_bytes") or 0)
                        script_backups["allocated"] += int(scan.get("allocated_bytes") or 0)
                        script_backups["files"] += int(scan.get("files") or 0)
                        if not scan.get("complete", True):
                            script_backups["complete"] = False
        except OSError:
            script_backups["complete"] = False
        items.append(
            {
                "id": "legacy.script_backups",
                "label": "script backups",
                "group": "protected_legacy",
                "kind": "directory",
                "category": "protected_legacy",
                "state": "present" if script_backups["entries"] else "absent",
                "logical_bytes": script_backups["logical"],
                "allocated_bytes": script_backups["allocated"],
                "files": script_backups["files"],
                "complete": script_backups["complete"],
                "note": "scripts/.backup-iter* deploy script backups; operator-managed, never auto-deleted",
            }
        )
        items.append(
            {
                "id": "managed.deploy_artifacts",
                "label": "compose/temp tarballs",
                "group": "managed",
                "kind": "files",
                "category": "managed",
                "state": "present" if artifact_bytes["files"] else "absent",
                "logical_bytes": artifact_bytes["logical"],
                "allocated_bytes": artifact_bytes["allocated"],
                "files": artifact_bytes["files"],
                "complete": artifact_bytes["complete"],
                "note": "deploy tarballs and temp artifacts in the compose directory",
            }
        )
        items.append(
            {
                "id": "legacy.compose_backups",
                "label": "compose backups",
                "group": "protected_legacy",
                "kind": "files",
                "category": "protected_legacy",
                "state": "present" if compose_bak["files"] else "absent",
                "logical_bytes": compose_bak["logical"],
                "allocated_bytes": compose_bak["allocated"],
                "files": compose_bak["files"],
                "complete": compose_bak["complete"],
                "note": "manual compose rollback copies; never auto-deleted",
            }
        )

    roots = list(legacy_roots or [])
    if compose_dir is not None:
        old_root = compose_dir / "backups"
        if not _is_inside(old_root, backup_dir) and old_root.resolve() != backup_dir.resolve():
            if old_root.exists():
                roots.append(old_root)
    seen_roots: set[str] = set()
    for index, root in enumerate(roots):
        root = Path(root)
        try:
            key = str(root.resolve())
        except OSError:
            key = str(root)
        if key in seen_roots:
            continue
        seen_roots.add(key)
        items.append(
            _item(
                f"legacy.root.{index}",
                f"legacy root {root.name}",
                "protected_legacy",
                root,
                note="known old backup root; requires manual decision per object",
                category="protected_legacy",
                seen=seen,
            )
        )

    # Unclassified data-dir siblings (never business media, which is excluded).
    try:
        known = {
            "cache", "runtime", "logs", "backups", "media", "thumbs", "rss", "library",
        }
        with os.scandir(data_dir) as entries:
            for entry in entries:
                if entry.name in known:
                    continue
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                if entry.name == "library-manifests":
                    continue
                items.append(
                    _item(
                        f"unknown.data.{entry.name}",
                        f"data/{entry.name}",
                        "unknown",
                        Path(entry.path),
                        note="unclassified data directory; not counted as reclaimable",
                        category="unknown",
                        seen=seen,
                    )
                )
    except OSError:
        pass

    # Top-level files in the data dir: persistent database/metadata vs
    # unclassified legacy artifacts. Hardlinks are deduped via the shared seen set.
    db_files = {"tgcopy.db", "tgcopy.db-wal", "tgcopy.db-shm"}
    meta_files = {"secret.key", ".instance.lock", "amane-marker.state.json"}
    file_buckets: dict[str, dict[str, Any]] = {
        "db": {"logical": 0, "allocated": 0, "files": 0, "complete": True},
        "meta": {"logical": 0, "allocated": 0, "files": 0, "complete": True},
        "other": {"logical": 0, "allocated": 0, "files": 0, "complete": True},
    }
    try:
        with os.scandir(data_dir) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    file_buckets["other"]["complete"] = False
                    continue
                if entry.name in db_files:
                    bucket = file_buckets["db"]
                elif entry.name in meta_files:
                    bucket = file_buckets["meta"]
                else:
                    bucket = file_buckets["other"]
                logical = info.st_size
                allocated = int(getattr(info, "st_blocks", 0) or 0) * 512
                if info.st_nlink > 1:
                    key = (info.st_dev, info.st_ino)
                    if key in seen:
                        logical = 0
                        allocated = 0
                    else:
                        seen.add(key)
                bucket["files"] += 1
                bucket["logical"] += logical
                bucket["allocated"] += allocated
    except OSError:
        for bucket in file_buckets.values():
            bucket["complete"] = False
    items.append(
        {
            "id": "managed.data_db",
            "label": "data/database",
            "group": "persistent",
            "kind": "files",
            "category": "persistent",
            "state": "present" if file_buckets["db"]["files"] else "absent",
            "logical_bytes": file_buckets["db"]["logical"],
            "allocated_bytes": file_buckets["db"]["allocated"],
            "files": file_buckets["db"]["files"],
            "complete": file_buckets["db"]["complete"],
            "note": "SQLite database, WAL and SHM (tgcopy.db*)",
        }
    )
    items.append(
        {
            "id": "managed.data_meta",
            "label": "data/metadata",
            "group": "persistent",
            "kind": "files",
            "category": "persistent",
            "state": "present" if file_buckets["meta"]["files"] else "absent",
            "logical_bytes": file_buckets["meta"]["logical"],
            "allocated_bytes": file_buckets["meta"]["allocated"],
            "files": file_buckets["meta"]["files"],
            "complete": file_buckets["meta"]["complete"],
            "note": "secret key, instance lock, Amane marker state (contents never read)",
        }
    )
    items.append(
        {
            "id": "unknown.data_files",
            "label": "data/top-level files",
            "group": "unknown",
            "kind": "files",
            "category": "unknown",
            "state": "present" if file_buckets["other"]["files"] else "absent",
            "logical_bytes": file_buckets["other"]["logical"],
            "allocated_bytes": file_buckets["other"]["allocated"],
            "files": file_buckets["other"]["files"],
            "complete": file_buckets["other"]["complete"],
            "note": "unclassified top-level files in the data dir (legacy artifacts); not counted as reclaimable",
        }
    )

    groups: dict[str, dict[str, Any]] = {
        group: {
            "logical_bytes": 0,
            "allocated_bytes": 0,
            "files": 0,
            "items": [],
            "complete": True,
        }
        for group in ("managed", "business", "persistent", "protected_legacy", "unknown")
    }
    categories: dict[str, dict[str, Any]] = {}
    for item in items:
        bucket = groups.setdefault(
            item["group"],
            {"logical_bytes": 0, "allocated_bytes": 0, "files": 0, "items": [], "complete": True},
        )
        bucket["logical_bytes"] += item["logical_bytes"]
        bucket["allocated_bytes"] += item["allocated_bytes"]
        bucket["files"] += item["files"]
        bucket["complete"] = bucket["complete"] and item["complete"]
        bucket["items"].append(item)
        cat = str(item.get("category") or item["group"])
        cat_bucket = categories.setdefault(
            cat,
            {"logical_bytes": 0, "allocated_bytes": 0, "files": 0, "items": 0, "complete": True},
        )
        cat_bucket["logical_bytes"] += item["logical_bytes"]
        cat_bucket["allocated_bytes"] += item["allocated_bytes"]
        cat_bucket["files"] += item["files"]
        cat_bucket["items"] += 1
        cat_bucket["complete"] = cat_bucket["complete"] and item["complete"]

    managed = groups["managed"]
    business = groups["business"]
    persistent = groups["persistent"]
    legacy = groups["protected_legacy"]
    unknown = groups["unknown"]
    known_total = (
        managed["logical_bytes"]
        + business["logical_bytes"]
        + persistent["logical_bytes"]
        + legacy["logical_bytes"]
        + unknown["logical_bytes"]
    )
    known_allocated = (
        managed["allocated_bytes"]
        + business["allocated_bytes"]
        + persistent["allocated_bytes"]
        + legacy["allocated_bytes"]
        + unknown["allocated_bytes"]
    )
    complete = all(group["complete"] for group in groups.values())
    return {
        "schema": SCHEMA,
        "generated_at": _iso(now),
        "budget_bytes": int(budget_bytes),
        "known_total_bytes": int(known_total),
        "known_total_allocated_bytes": int(known_allocated),
        "over_budget": bool(known_total > budget_bytes),
        "managed_bytes": int(managed["logical_bytes"]),
        "managed_allocated_bytes": int(managed["allocated_bytes"]),
        "business_bytes": int(business["logical_bytes"]),
        "business_allocated_bytes": int(business["allocated_bytes"]),
        "persistent_bytes": int(persistent["logical_bytes"]),
        "persistent_allocated_bytes": int(persistent["allocated_bytes"]),
        "rebuildable_bytes": int(categories.get("rebuildable", {}).get("logical_bytes", 0)),
        "protected_legacy_bytes": int(legacy["logical_bytes"]),
        "protected_legacy_allocated_bytes": int(legacy["allocated_bytes"]),
        "unknown_bytes": int(unknown["logical_bytes"]),
        "unknown_allocated_bytes": int(unknown["allocated_bytes"]),
        "complete": bool(complete),
        "groups": groups,
        "categories": categories,
        "business_media": {
            "measured": False,
            "note": "library media lives on separate library roots and is not measured; RSS assets are counted in the business category",
            "rss_bytes": int(business["logical_bytes"]),
        },
        "reclaimable_bytes": None,
        "reclaimable_note": "known over budget does not mean reclaimable; see pending approval list and maintenance plan",
    }


def _is_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, OSError):
        return False


def _file_type(name: str) -> str:
    if name.endswith(".manifest.json"):
        return "manifest"
    if name.endswith(".secret.key"):
        return "secret_copy"
    if name.endswith(".compose.yml"):
        return "compose_copy"
    if name.endswith(".db"):
        return "backup_db"
    if name.endswith("-wal"):
        return "db_wal"
    if name.endswith("-shm"):
        return "db_shm"
    if name.endswith((".log", ".txt")):
        return "log"
    return "unknown"


def _set_name(name: str) -> str:
    for suffix in (".manifest.json", ".secret.key", ".compose.yml", "-wal", "-shm"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _small_sha(path: Path, limit: int = 4 * MIB) -> str:
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return ""
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return ""


def inventory_backups(
    *,
    roots: list[dict[str, Any]],
    now: datetime | None = None,
    sets_by_name: dict[str, dict[str, Any]] | None = None,
    protected_names: set[str] | None = None,
    retained_names: set[str] | None = None,
) -> dict[str, Any]:
    """List every backup-related file with a read-only classification.

    `roots` items are {"id": str, "path": Path, "role": "managed"|"app"|"legacy"|"logs"}.
    Nothing is deleted; the caller decides per object.
    """
    now = now or datetime.now(timezone.utc)
    sets_by_name = sets_by_name or {}
    protected_names = protected_names or set()
    retained_names = retained_names or set()
    items: list[dict[str, Any]] = []
    complete = True
    seen_sha: dict[str, str] = {}
    for root in roots:
        root_id = str(root["id"])
        root_path = Path(root["path"])
        role = str(root.get("role") or "legacy")
        if not root_path.is_dir():
            complete = False
            continue
        stack = [root_path]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            complete = False
                            continue
                        path = Path(entry.path)
                        rel = path.relative_to(root_path).as_posix()
                        item_id = f"{root_id}:{rel}"
                        kind = _file_type(entry.name)
                        set_name = _set_name(entry.name)
                        record = sets_by_name.get(set_name)
                        classification = CLASS_UNKNOWN
                        action = "none"
                        reason = ""
                        if role == "legacy":
                            if kind == "unknown":
                                classification = CLASS_UNKNOWN
                                reason = "unrecognized_file_in_legacy_root"
                            else:
                                classification = CLASS_MANUAL
                                reason = "legacy_root_requires_manual_decision"
                        elif role == "logs":
                            classification = CLASS_MANUAL
                            reason = "historical_logs_rotation_pending"
                        elif record is not None:
                            if record.get("restore_complete") or set_name in protected_names:
                                classification = CLASS_PROTECTED
                                action = "keep"
                                reason = "protected_restore_material"
                            elif record.get("kind") == "verified" and set_name in retained_names:
                                classification = CLASS_MANUAL
                                action = "keep"
                                reason = "verified_set_within_retention"
                            elif record.get("kind") == "verified":
                                classification = CLASS_SAFE
                                action = "eligible_for_policy_removal"
                                reason = "verified_db_only_set_outside_retention"
                            elif record.get("kind") in ("legacy",):
                                classification = CLASS_MANUAL
                                reason = "legacy_backup_without_manifest"
                            else:
                                classification = CLASS_MANUAL
                                reason = f"set_{record.get('kind')}_requires_review"
                        else:
                            if kind in ("secret_copy", "compose_copy", "manifest") and not (
                                root_path / (set_name + ".db")
                            ).exists():
                                classification = CLASS_MANUAL
                                reason = "orphan_sidecar_without_database"
                            elif kind == "unknown":
                                classification = CLASS_UNKNOWN
                                reason = "unrecognized_file"
                            else:
                                classification = CLASS_MANUAL
                                reason = "no_matching_verified_set"

                        sha = _small_sha(path) if info.st_size <= 4 * MIB else ""
                        duplicate_of = seen_sha.get(sha) if sha else None
                        if sha and duplicate_of is None:
                            seen_sha[sha] = item_id
                        manifest = (record or {}).get("manifest") or {}
                        items.append(
                            {
                                "id": item_id,
                                "root": root_id,
                                "relative_path": rel,
                                "type": kind,
                                "classification": classification,
                                "action": action,
                                "reason": reason,
                                "logical_bytes": info.st_size,
                                "allocated_bytes": int(getattr(info, "st_blocks", 0) or 0) * 512,
                                "mtime": _iso(datetime.fromtimestamp(info.st_mtime, timezone.utc)),
                                "age_seconds": max(0, int(now.timestamp() - info.st_mtime)),
                                "mode": f"{stat.S_IMODE(info.st_mode):04o}",
                                "uid": info.st_uid,
                                "links": info.st_nlink,
                                "inode": info.st_ino,
                                "revision": manifest.get("revision"),
                                "version": manifest.get("source_version") or manifest.get("source_deployment", {}).get("version"),
                                "image_id": manifest.get("source_image_id"),
                                "duplicate_of": duplicate_of,
                                "set": set_name if record is not None else None,
                            }
                        )
            except OSError:
                complete = False
    summary = {
        name: {"files": 0, "logical_bytes": 0, "allocated_bytes": 0} for name in CLASSES
    }
    for item in items:
        bucket = summary[item["classification"]]
        bucket["files"] += 1
        bucket["logical_bytes"] += item["logical_bytes"]
        bucket["allocated_bytes"] += item["allocated_bytes"]
    return {
        "schema": INVENTORY_SCHEMA,
        "generated_at": _iso(now),
        "complete": complete,
        "items": items,
        "summary": summary,
        "read_only": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only tg-copy disk ledger / backup inventory")
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--compose-dir", type=Path)
    parser.add_argument("--legacy-root", type=Path, action="append", default=[])
    parser.add_argument("--inventory", action="store_true", help="also print the per-file backup inventory")
    parser.add_argument("--json", action="store_true", help="compact JSON output")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    ledger = collect_ledger(
        state_dir=args.state_dir,
        data_dir=args.data_dir,
        backup_dir=args.backup_dir,
        compose_dir=args.compose_dir,
        legacy_roots=args.legacy_root,
        now=now,
    )
    payload: dict[str, Any] = {"ledger": ledger}
    if args.inventory:
        roots = [
            {"id": "managed", "path": args.backup_dir, "role": "managed"},
            {"id": "app", "path": args.data_dir / "backups", "role": "app"},
            {"id": "logs", "path": args.data_dir / "logs", "role": "logs"},
        ]
        for index, legacy in enumerate(args.legacy_root):
            roots.append({"id": f"legacy{index}", "path": legacy, "role": "legacy"})
        if args.compose_dir:
            old = args.compose_dir / "backups"
            if old.is_dir():
                roots.append({"id": "old", "path": old, "role": "legacy"})
        payload["inventory"] = inventory_backups(roots=roots, now=now)
    print(json.dumps(payload, ensure_ascii=False, indent=None if args.json else 2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
