#!/usr/bin/env python3
"""Host-side storage lifecycle governance for tg-copy.

The application container never talks to Docker and never deletes host files.
This operator-side component inventories disk usage, plans retention, and applies
exact, allowlisted actions under the same lock as deployments. Dry-run is the
default; only --apply (or the post-deploy hook) changes anything.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backup_sqlite

SCHEMA_VERSION = 1
STATUS_SCHEMA = "tgcopy-storage-status-1"
AUDIT_SCHEMA = "tgcopy-storage-audit-1"
STATE_SCHEMA = "tgcopy-storage-state-1"
MANIFEST_SCHEMA = "tgcopy-backup-set-1"
POLICY_VERSION = "storage-policy-067"
LOCK_NAME = ".deploy.lock"
MANIFEST_SUFFIX = ".manifest.json"

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024
HOUR = 3600


class StorageError(RuntimeError):
    pass


class DockerError(StorageError):
    pass


@dataclass(frozen=True)
class Policy:
    service: str = "tg-copy"
    images_keep: int = 2
    backup_keep: int = 3
    backup_min_restore_sets: int = 2
    host_free_warn_ratio: float = 0.20
    host_free_warn_min_bytes: int = 12 * GIB
    host_free_hard_ratio: float = 0.10
    host_free_hard_min_bytes: int = 8 * GIB
    managed_overhead_soft_bytes: int = 5 * GIB
    backup_soft_bytes: int = GIB
    cache_soft_bytes: int = 2 * GIB
    log_max_size: str = "10m"
    log_max_file: int = 3
    audit_max_entries: int = 30
    audit_max_bytes: int = 5 * MIB
    status_max_bytes: int = 64 * 1024
    staging_max_age_seconds: int = 24 * HOUR
    temp_backup_max_age_seconds: int = 6 * HOUR
    reserve_bytes: int = 512 * MIB
    pinned_images: tuple[str, ...] = ()
    pinned_backups: tuple[str, ...] = ()

    @classmethod
    def load(cls, path: Path | None) -> "Policy":
        if path is None:
            return cls()
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise StorageError("policy must be a JSON object")
        known = {item.name for item in fields(cls)}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise StorageError(f"unknown policy keys: {unknown}")
        if "pinned_images" in raw:
            raw["pinned_images"] = tuple(str(v) for v in raw["pinned_images"])
        if "pinned_backups" in raw:
            raw["pinned_backups"] = tuple(str(v) for v in raw["pinned_backups"])
        return cls(**raw)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_UNITS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "m": 1024**2,
    "g": 1024**3,
    "t": 1024**4,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}
_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)\s*$")


def parse_size(value: Any) -> int:
    if isinstance(value, (int, float)):
        return int(value)
    match = _SIZE_RE.match(str(value))
    if not match:
        return 0
    unit = match.group(2).lower()
    if unit not in _UNITS:
        return 0
    return int(float(match.group(1)) * _UNITS[unit])


class Docker:
    """Thin docker CLI adapter (list args, no shell, bounded timeouts)."""

    def run_result(self, args: list[str], *, timeout: float = 30.0) -> tuple[int, str, str]:
        binary = os.environ.get("TGCOPY_DOCKER_BIN", "docker")
        try:
            proc = subprocess.run(
                [binary, *args],
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DockerError(f"docker {args[0]} unavailable: {exc}") from exc
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    def run(self, args: list[str], *, timeout: float = 30.0) -> str:
        rc, stdout, stderr = self.run_result(args, timeout=timeout)
        if rc != 0:
            raise DockerError(f"docker {args[0]} failed rc={rc}: {stderr.strip()[:240]}")
        return stdout


@dataclass
class ImageInfo:
    id: str
    tags: list[str] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)
    size_bytes: int = 0
    unique_bytes: int = 0
    shared_bytes: int = 0
    created_at: str = ""


@dataclass
class ContainerInfo:
    id: str
    name: str
    image_id: str
    image_ref: str
    state: str
    labels: dict[str, str]
    log_config: dict[str, Any]
    log_path: str


@dataclass
class DockerInventory:
    available: bool = False
    error: str | None = None
    images: dict[str, ImageInfo] = field(default_factory=dict)
    containers: list[ContainerInfo] = field(default_factory=list)
    compose_images: list[str] = field(default_factory=list)
    current_container_id: str | None = None
    current_log_config: dict[str, Any] | None = None
    current_log_path: str | None = None


def inspect_docker(docker: Any, compose: Path | None, service: str) -> DockerInventory:
    inv = DockerInventory()
    try:
        df_raw = docker.run(["system", "df", "-v", "--format", "{{json .}}"]) or "{}"
        df = json.loads(df_raw)
        rows = docker.run(["image", "ls", "-a", "--no-trunc", "--format", "{{json .}}"]) or ""
        images: dict[str, ImageInfo] = {}
        for line in rows.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            image_id = row.get("ID") or ""
            if not image_id:
                continue
            info = images.setdefault(image_id, ImageInfo(id=image_id))
            repo = row.get("Repository") or ""
            tag = row.get("Tag") or ""
            if repo and repo != "<none>" and tag and tag != "<none>":
                ref = f"{repo}:{tag}"
                if ref not in info.tags:
                    info.tags.append(ref)
            info.size_bytes = max(info.size_bytes, parse_size(row.get("Size")))
        for row in df.get("Images") or []:
            image_id = row.get("ID") or ""
            info = images.get(image_id)
            if info is None:
                continue
            info.unique_bytes = parse_size(row.get("UniqueSize"))
            info.shared_bytes = parse_size(row.get("SharedSize"))
        ids = list(images)
        if ids:
            inspected = json.loads(docker.run(["image", "inspect", *ids]))
            for item in inspected:
                info = images.get(item.get("Id") or "")
                if info is None:
                    continue
                labels = ((item.get("Config") or {}).get("Labels") or {}) or {}
                info.labels = {str(k): str(v) for k, v in labels.items()}
                info.size_bytes = int(item.get("Size") or info.size_bytes)
                info.created_at = str(item.get("Created") or "")
                repo_tags = [t for t in (item.get("RepoTags") or []) if t]
                if repo_tags:
                    info.tags = list(dict.fromkeys(repo_tags))
        cids = (docker.run(["ps", "-aq"]) or "").split()
        containers: list[ContainerInfo] = []
        if cids:
            inspected = json.loads(docker.run(["inspect", *cids]))
            for item in inspected:
                config = item.get("Config") or {}
                host = item.get("HostConfig") or {}
                log_cfg = host.get("LogConfig") or {}
                containers.append(
                    ContainerInfo(
                        id=item.get("Id") or "",
                        name=(item.get("Name") or "").lstrip("/"),
                        image_id=item.get("Image") or "",
                        image_ref=config.get("Image") or "",
                        state=((item.get("State") or {}).get("Status") or ""),
                        labels=config.get("Labels") or {},
                        log_config={"Type": log_cfg.get("Type"), "Config": log_cfg.get("Config") or {}},
                        log_path=item.get("LogPath") or "",
                    )
                )
        compose_images: list[str] = []
        current: str | None = None
        if compose is not None and compose.is_file():
            compose_images = [
                line.strip()
                for line in (docker.run(["compose", "-f", str(compose), "config", "--images"]) or "").splitlines()
                if line.strip()
            ]
            ps_out = (docker.run(["compose", "-f", str(compose), "ps", "-q", service]) or "").strip()
            lines = [line.strip() for line in ps_out.splitlines() if line.strip()]
            if len(lines) == 1:
                current = lines[0]
        inv.available = True
        inv.images = images
        inv.containers = containers
        inv.compose_images = compose_images
        inv.current_container_id = current
        for container in containers:
            if current and container.id == current:
                inv.current_log_config = container.log_config
                inv.current_log_path = container.log_path
    except (DockerError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        inv.available = False
        inv.error = str(exc)[:240]
    return inv


def _image_refs_to_ids(inv: DockerInventory, refs: list[str]) -> set[str]:
    wanted = set(refs)
    found: set[str] = set()
    for image_id, info in inv.images.items():
        if any(tag in wanted for tag in info.tags):
            found.add(image_id)
    return found


def _image_identity_valid(info: ImageInfo, service: str) -> bool:
    labels = info.labels
    return (
        labels.get("org.opencontainers.image.title") == service
        and bool(labels.get("org.opencontainers.image.revision"))
        and bool(labels.get("org.opencontainers.image.version"))
    )


def classify_images(
    inv: DockerInventory, state: dict[str, Any], policy: Policy
) -> dict[str, Any]:
    protected: dict[str, list[str]] = {}
    tgcopy_ids: list[str] = []

    def protect(image_id: str, reason: str) -> None:
        if image_id and image_id in inv.images:
            protected.setdefault(image_id, [])
            if reason not in protected[image_id]:
                protected[image_id].append(reason)

    if not inv.available:
        return {"protected": protected, "tgcopy_ids": [], "candidates": [], "remove": []}

    current_id = None
    if inv.current_container_id:
        for container in inv.containers:
            if container.id == inv.current_container_id:
                current_id = container.image_id
    if current_id:
        protect(current_id, "current_container")
    for container in inv.containers:
        protect(container.image_id, "container_reference")
    for image_id in _image_refs_to_ids(inv, inv.compose_images):
        protect(image_id, "compose_selected")
    current_state = state.get("current") or {}
    rollback_state = state.get("rollback") or {}
    if current_state.get("image_id"):
        protect(str(current_state["image_id"]), "ledger_current")
    if rollback_state.get("image_id"):
        protect(str(rollback_state["image_id"]), "verified_rollback")
    for pin in policy.pinned_images:
        if pin in inv.images:
            protect(pin, "pinned")
        else:
            for image_id, info in inv.images.items():
                if pin in info.tags:
                    protect(image_id, "pinned")

    for image_id, info in inv.images.items():
        tags = info.tags
        if any(tag.startswith(f"{policy.service}:") for tag in tags):
            tgcopy_ids.append(image_id)
        if not tags:
            if any(tag.startswith(f"{policy.service}:") for tag in tags) or _image_identity_valid(info, policy.service):
                protect(image_id, "untagged_unknown")
            continue
        if not all(tag.startswith(f"{policy.service}:") for tag in tags):
            if any(tag.startswith(f"{policy.service}:") for tag in tags):
                protect(image_id, "foreign_tag")
            continue
        if not _image_identity_valid(info, policy.service):
            protect(image_id, "unknown_identity")

    candidates = [i for i in tgcopy_ids if i not in protected]
    rollback_verified = bool(rollback_state.get("image_id")) and str(rollback_state["image_id"]) in inv.images
    if not rollback_verified and policy.images_keep >= 2:
        spare = sorted(
            (inv.images[i] for i in candidates if i != current_id),
            key=lambda info: info.created_at or "",
            reverse=True,
        )
        if spare:
            protect(spare[0].id, "unverified_rollback")
            candidates = [i for i in candidates if i != spare[0].id]

    candidates.sort(key=lambda image_id: inv.images[image_id].created_at or "")
    remove: list[str] = []
    remaining = len(tgcopy_ids)
    for image_id in candidates:
        if remaining <= policy.images_keep:
            break
        remove.append(image_id)
        remaining -= 1
    return {
        "protected": protected,
        "tgcopy_ids": tgcopy_ids,
        "candidates": candidates,
        "remove": remove,
    }


def _manifest_path(backup_path: Path) -> Path:
    return backup_path.with_name(backup_path.name + MANIFEST_SUFFIX)


def _read_json_file(path: Path, max_bytes: int = 1024 * 1024) -> Any:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StorageError(f"not a regular file: {path.name}")
        if st.st_size > max_bytes:
            raise StorageError(f"json too large: {path.name}")
        data = b""
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            data += chunk
            if len(data) > max_bytes:
                raise StorageError(f"json too large: {path.name}")
        return json.loads(data.decode("utf-8"))
    finally:
        os.close(fd)


def _atomic_write_json(
    path: Path,
    payload: Any,
    *,
    mode: int = 0o640,
    gid: int | None = None,
    max_bytes: int | None = None,
) -> None:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if max_bytes is not None and len(data) > max_bytes:
        raise StorageError(f"snapshot exceeds {max_bytes} bytes")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        mode,
    )
    try:
        try:
            os.write(fd, data)
            os.fsync(fd)
            os.fchmod(fd, mode)
            if gid is not None:
                try:
                    os.fchown(fd, -1, gid)
                except PermissionError:
                    pass
        finally:
            os.close(fd)
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise
    dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _safe_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    try:
        return os.path.realpath(path) == str(path.absolute())
    except OSError:
        return False


def _dir_size(path: Path) -> tuple[int, bool]:
    total = 0
    complete = True
    if not path.exists():
        return 0, True
    if not _safe_dir(path):
        return 0, False
    stack = [path]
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
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        complete = False
        except OSError:
            complete = False
    return total, complete


def _fs_inventory(path: Path) -> dict[str, Any]:
    st = os.statvfs(path)
    total = int(st.f_blocks * st.f_frsize)
    free = int(st.f_bavail * st.f_frsize)
    used = max(0, total - free)
    inodes_total = int(st.f_files)
    inodes_free = int(st.f_ffree)
    return {
        "total_bytes": total,
        "free_bytes": free,
        "used_bytes": used,
        "free_percent": round((free / total) * 100, 1) if total else 0.0,
        "inodes_total": inodes_total,
        "inodes_free": inodes_free,
    }


def _thresholds(fs: dict[str, Any], policy: Policy) -> dict[str, int]:
    total = int(fs["total_bytes"])
    return {
        "host_free_warn_bytes": max(int(total * policy.host_free_warn_ratio), policy.host_free_warn_min_bytes),
        "host_free_hard_bytes": max(int(total * policy.host_free_hard_ratio), policy.host_free_hard_min_bytes),
        "managed_overhead_soft_bytes": policy.managed_overhead_soft_bytes,
        "backup_soft_bytes": policy.backup_soft_bytes,
        "cache_soft_bytes": policy.cache_soft_bytes,
        "images_keep": policy.images_keep,
        "backup_keep": policy.backup_keep,
        "backup_min_restore_sets": policy.backup_min_restore_sets,
    }


def _secret_key_info(data_dir: Path) -> tuple[bool, str | None]:
    path = data_dir / "secret.key"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False, None
    if not stat.S_ISREG(st.st_mode):
        return False, None
    return True, f"{stat.S_IMODE(st.st_mode):04o}"


def _db_sizes(db: Path) -> dict[str, int]:
    out = {"database_bytes": 0, "wal_bytes": 0, "shm_bytes": 0}
    for key, suffix in (("database_bytes", ""), ("wal_bytes", "-wal"), ("shm_bytes", "-shm")):
        path = Path(str(db) + suffix)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(st.st_mode):
            out[key] = st.st_size
    return out


def _base_manifest(
    result: dict[str, Any],
    *,
    backup_file: str,
    source: str,
    state: dict[str, Any],
    data_dir: Path,
    now: datetime,
    deployment_status: str,
) -> dict[str, Any]:
    secret_present, secret_mode = _secret_key_info(data_dir)
    current = state.get("current") or {}
    rollback = state.get("rollback") or {}
    return {
        "schema": MANIFEST_SCHEMA,
        "backup_file": backup_file,
        "created_at": _iso(now),
        "verified_at": _iso(now),
        "bytes": int(result.get("bytes") or 0),
        "sha256": str(result.get("sha256") or ""),
        "integrity": str(result.get("integrity") or ""),
        "revision": str(result.get("revision") or ""),
        "files": int(result.get("files") or 0),
        "parts": int(result.get("parts") or 0),
        "jobs": int(result.get("jobs") or 0),
        "cleanups": int(result.get("cleanups") or 0),
        "source": source,
        "deployment_status": deployment_status,
        "deployed_at": None,
        "source_image_id": str(current.get("image_id") or ""),
        "source_image_ref": str(current.get("image_ref") or ""),
        "source_version": str(current.get("version") or ""),
        "rollback_image_id": str(rollback.get("image_id") or ""),
        "rollback_image_ref": str(rollback.get("image_ref") or ""),
        "rollback_compose_ref": str(rollback.get("image_ref") or ""),
        "secret_key_present": secret_present,
        "secret_key_mode": secret_mode,
        "migration_checkpoint": False,
        "pinned": False,
        "manual": False,
    }


def write_manifest(backup_path: Path, manifest: dict[str, Any]) -> Path:
    path = _manifest_path(backup_path)
    _atomic_write_json(path, manifest, mode=0o600)
    return path


def _unique_backup_path(backup_dir: Path, base: str, suffix: str = ".db") -> Path:
    candidate = backup_dir / f"{base}{suffix}"
    counter = 2
    while os.path.lexists(candidate):
        candidate = backup_dir / f"{base}-{counter}{suffix}"
        counter += 1
    return candidate


def create_backup_set(
    *,
    db: Path,
    backup_dir: Path,
    data_dir: Path,
    source: str,
    state: dict[str, Any],
    policy: Policy,
    now: datetime | None = None,
    deployment_status: str = "verified",
) -> tuple[Path, dict[str, Any]]:
    if not db.is_file():
        raise StorageError(f"database not found: {db}")
    now = now or _now()
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    destination = _unique_backup_path(backup_dir, f"tgcopy-{source}-{stamp}")
    result = backup_sqlite.backup(db, destination)
    if result.get("integrity") != "ok" or not result.get("revision"):
        raise StorageError("backup verification failed")
    manifest = _base_manifest(
        result,
        backup_file=destination.name,
        source=source,
        state=state,
        data_dir=data_dir,
        now=now,
        deployment_status=deployment_status,
    )
    write_manifest(destination, manifest)
    return destination, manifest


def _verify_manifest(backup_path: Path, manifest: Any) -> tuple[bool, str]:
    if not isinstance(manifest, dict):
        return False, "manifest_not_object"
    if manifest.get("schema") != MANIFEST_SCHEMA:
        return False, "manifest_schema"
    if manifest.get("backup_file") != backup_path.name:
        return False, "manifest_name_mismatch"
    if manifest.get("integrity") != "ok" or not manifest.get("revision"):
        return False, "manifest_integrity"
    if _parse_iso(manifest.get("created_at")) is None:
        return False, "manifest_created_at"
    try:
        st = os.lstat(backup_path)
    except FileNotFoundError:
        return False, "backup_missing"
    if not stat.S_ISREG(st.st_mode):
        return False, "backup_not_regular"
    if int(manifest.get("bytes") or -1) != st.st_size:
        return False, "manifest_size_mismatch"
    if str(manifest.get("sha256") or "") != _sha256(backup_path):
        return False, "manifest_sha256_mismatch"
    return True, "ok"


def scan_backups(
    backup_dir: Path, policy: Policy, *, verify_hash: bool = True
) -> dict[str, Any]:
    sets: list[dict[str, Any]] = []
    legacy_bytes = 0
    orphan_manifests = 0
    if not backup_dir.is_dir():
        return {
            "sets": [],
            "verified": [],
            "legacy_sets": 0,
            "legacy_bytes": 0,
            "managed_bytes": 0,
            "total_bytes": 0,
            "orphan_manifests": 0,
            "scan_complete": False,
        }
    scan_complete = _safe_dir(backup_dir)
    for entry in sorted(os.scandir(backup_dir), key=lambda item: item.name):
        name = entry.name
        if name.endswith(MANIFEST_SUFFIX):
            continue
        if not name.endswith(".db"):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        path = backup_dir / name
        manifest_file = _manifest_path(path)
        manifest = None
        manifest_present = False
        if os.path.lexists(manifest_file):
            manifest_present = True
            try:
                manifest = _read_json_file(manifest_file, max_bytes=256 * 1024)
            except (StorageError, OSError, ValueError, json.JSONDecodeError):
                manifest = None
        kind = "legacy"
        reasons: list[str] = []
        if manifest_present:
            if manifest is None:
                kind = "invalid"
                reasons.append("manifest_unreadable")
            else:
                ok, why = _verify_manifest(path, manifest) if verify_hash else (True, "unverified_hash")
                if not ok:
                    kind = "invalid"
                    reasons.append(why)
                else:
                    status = manifest.get("deployment_status")
                    if status in ("deployed", "verified"):
                        kind = "verified"
                    elif status == "pending":
                        kind = "pending"
                        reasons.append("deployment_pending")
                    elif status == "failed":
                        kind = "failed"
                        reasons.append("deployment_failed")
                    else:
                        kind = "invalid"
                        reasons.append("manifest_status")
        else:
            reasons.append("legacy_no_manifest")
        record = {
            "name": name,
            "path": path,
            "bytes": st.st_size,
            "sha256": (manifest or {}).get("sha256", ""),
            "created_at": (manifest or {}).get("created_at") or _iso(datetime.fromtimestamp(st.st_mtime, timezone.utc)),
            "kind": kind,
            "manifest": manifest,
            "reasons": reasons,
            "manifest_path": str(manifest_file) if manifest_present else "",
            "mtime_ns": st.st_mtime_ns,
            "inode": st.st_ino,
        }
        sets.append(record)
        if kind == "legacy":
            legacy_bytes += st.st_size
    # Orphan manifests (no matching db) are reported, never touched.
    for entry in os.scandir(backup_dir):
        if not entry.name.endswith(MANIFEST_SUFFIX):
            continue
        db_name = entry.name[: -len(MANIFEST_SUFFIX)]
        if not os.path.lexists(backup_dir / db_name):
            orphan_manifests += 1
    verified = [item for item in sets if item["kind"] == "verified"]
    verified.sort(key=lambda item: (str(item["created_at"]), item["name"]), reverse=True)
    managed_bytes = sum(item["bytes"] for item in sets if item["kind"] != "legacy")
    total_bytes = sum(item["bytes"] for item in sets)
    return {
        "sets": sets,
        "verified": verified,
        "legacy_sets": sum(1 for item in sets if item["kind"] == "legacy"),
        "legacy_bytes": legacy_bytes,
        "managed_bytes": managed_bytes,
        "total_bytes": total_bytes,
        "orphan_manifests": orphan_manifests,
        "scan_complete": scan_complete,
    }


def _backup_protection_reasons(
    item: dict[str, Any],
    *,
    verified: list[dict[str, Any]],
    state: dict[str, Any],
    policy: Policy,
    current_revision: str | None,
) -> list[str]:
    reasons: list[str] = []
    manifest = item.get("manifest") or {}
    if item["name"] in policy.pinned_backups:
        reasons.append("pinned")
    if manifest.get("pinned"):
        reasons.append("pinned")
    if manifest.get("manual") or manifest.get("unique_copy"):
        reasons.append("manual_or_unique_copy")
    if manifest.get("migration_checkpoint"):
        reasons.append("migration_checkpoint")
    if item["kind"] != "verified":
        reasons.append("not_verified")
    deployed = [v for v in verified if (v.get("manifest") or {}).get("deployment_status") == "deployed"]
    if deployed and item["name"] == deployed[0]["name"]:
        reasons.append("latest_successful_deployment")
    rollback_id = str((state.get("rollback") or {}).get("image_id") or "")
    if rollback_id and manifest.get("source_image_id") == rollback_id:
        reasons.append("rollback_compatible")
    revision = manifest.get("revision")
    if revision:
        same_revision = [v for v in verified if (v.get("manifest") or {}).get("revision") == revision]
        if len(same_revision) == 1:
            reasons.append("unique_revision")
    if current_revision and revision and revision == current_revision and item["name"] == verified[0]["name"]:
        reasons.append("latest_verified")
    return reasons


def plan_backup_removals(
    backups: dict[str, Any], *, state: dict[str, Any], policy: Policy, current_revision: str | None
) -> dict[str, Any]:
    verified = backups["verified"]
    keep = verified[: policy.backup_keep]
    older = verified[policy.backup_keep :]
    protected: dict[str, list[str]] = {}
    for item in verified:
        reasons = _backup_protection_reasons(
            item, verified=verified, state=state, policy=policy, current_revision=current_revision
        )
        if reasons:
            protected[item["name"]] = reasons
    remove: list[dict[str, Any]] = []
    for item in older:
        reasons = _backup_protection_reasons(
            item, verified=verified, state=state, policy=policy, current_revision=current_revision
        )
        if reasons:
            protected[item["name"]] = sorted(set(protected.get(item["name"], []) + reasons))
            continue
        remove.append(item)
    return {
        "keep": [item["name"] for item in keep],
        "older": [item["name"] for item in older],
        "remove": remove,
        "protected": protected,
        "remove_bytes": sum(item["bytes"] for item in remove),
    }


def _scan_staging(
    backup_dir: Path, runtime_dir: Path, policy: Policy, now: datetime
) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    complete = True

    def consider(directory: Path, predicate: Any, max_age: int) -> None:
        nonlocal complete
        if not directory.exists():
            return
        if not _safe_dir(directory):
            complete = False
            return
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                        if not predicate(entry.name):
                            continue
                        st = entry.stat(follow_symlinks=False)
                        age = now.timestamp() - st.st_mtime
                        if age < max_age:
                            continue
                        files.append(
                            {
                                "dir": str(directory),
                                "name": entry.name,
                                "bytes": st.st_size,
                                "inode": st.st_ino,
                                "mtime_ns": st.st_mtime_ns,
                            }
                        )
                    except OSError:
                        complete = False
        except OSError:
            complete = False

    consider(
        backup_dir,
        lambda name: name.startswith(".") and name.endswith(".tmp"),
        policy.temp_backup_max_age_seconds,
    )
    for sub in ("staging", "tmp"):
        consider(runtime_dir / sub, lambda name: True, policy.staging_max_age_seconds)
    return {"files": files, "bytes": sum(item["bytes"] for item in files), "complete": complete}


def _log_compliance(log_config: dict[str, Any] | None, policy: Policy) -> dict[str, Any]:
    if not log_config:
        return {"known": False, "driver": None, "max_size": None, "max_file": None, "compliant": None}
    driver = log_config.get("Type")
    opts = log_config.get("Config") or {}
    max_size = opts.get("max-size")
    max_file_raw = opts.get("max-file")
    try:
        max_file = int(max_file_raw) if max_file_raw is not None else None
    except (TypeError, ValueError):
        max_file = None
    compliant = driver == "json-file" and max_size == policy.log_max_size and max_file == policy.log_max_file
    return {
        "known": True,
        "driver": driver,
        "max_size": max_size,
        "max_file": max_file,
        "compliant": compliant,
    }


def _safe_unlink_dir(directory: Path, name: str, expected: dict[str, Any] | None = None) -> bool:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    dir_fd = os.open(directory, flags)
    try:
        try:
            st = os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(st.st_mode):
            raise StorageError(f"refusing to unlink non-regular file: {name}")
        if expected is not None:
            if expected.get("inode") and int(expected["inode"]) != st.st_ino:
                raise StorageError(f"inode changed before delete: {name}")
            if expected.get("mtime_ns") and int(expected["mtime_ns"]) != st.st_mtime_ns:
                raise StorageError(f"mtime changed before delete: {name}")
            if expected.get("bytes") is not None and int(expected["bytes"]) != st.st_size:
                raise StorageError(f"size changed before delete: {name}")
        os.unlink(name, dir_fd=dir_fd)
        return True
    finally:
        os.close(dir_fd)


def _read_state(path: Path) -> dict[str, Any]:
    if not os.path.lexists(path):
        return {}
    try:
        raw = _read_json_file(path, max_bytes=256 * 1024)
    except (StorageError, OSError, ValueError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict) or raw.get("schema") != STATE_SCHEMA:
        return {}
    return raw


def _write_state(path: Path, state: dict[str, Any]) -> None:
    _atomic_write_json(path, state, mode=0o600)


def current_revision(db: Path) -> str | None:
    if not db.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = conn.execute("select version_num from alembic_version").fetchone()
            return str(row[0]) if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _deployment_info(docker: Any, container_id: str | None) -> dict[str, Any] | None:
    if not container_id:
        return None
    try:
        raw = docker.run(["inspect", container_id])
        items = json.loads(raw)
    except (DockerError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(items, list) or len(items) != 1:
        return None
    item = items[0]
    labels = ((item.get("Config") or {}).get("Labels") or {}) or {}
    health = ((item.get("State") or {}).get("Health") or {}).get("Status") or "none"
    return {
        "container": container_id,
        "image_id": item.get("Image") or "",
        "image_ref": (item.get("Config") or {}).get("Image") or "",
        "version": labels.get("org.opencontainers.image.version") or "",
        "revision": labels.get("org.opencontainers.image.revision") or "",
        "title": labels.get("org.opencontainers.image.title") or "",
        "health": health,
        "state": ((item.get("State") or {}).get("Status") or ""),
    }


def image_facts(docker: Any, image_ref: str) -> dict[str, Any]:
    try:
        items = json.loads(docker.run(["image", "inspect", image_ref]))
    except (DockerError, ValueError, json.JSONDecodeError) as exc:
        raise StorageError(f"image inspect failed for {image_ref}: {exc}") from exc
    if not isinstance(items, list) or not items:
        raise StorageError(f"image not found: {image_ref}")
    item = items[0]
    labels = ((item.get("Config") or {}).get("Labels") or {}) or {}
    return {
        "id": item.get("Id") or "",
        "ref": image_ref,
        "size_bytes": int(item.get("Size") or 0),
        "labels": labels,
        "version": labels.get("org.opencontainers.image.version") or "",
        "revision": labels.get("org.opencontainers.image.revision") or "",
        "title": labels.get("org.opencontainers.image.title") or "",
    }


def current_deployment(docker: Any, compose: Path, service: str) -> dict[str, Any] | None:
    try:
        ps_out = (docker.run(["compose", "-f", str(compose), "ps", "-q", service]) or "").strip()
    except DockerError:
        return None
    lines = [line.strip() for line in ps_out.splitlines() if line.strip()]
    if len(lines) != 1:
        return None
    return _deployment_info(docker, lines[0])


def assert_disk_admission(
    *,
    compose: Path,
    db: Path,
    image: str,
    docker: Any,
    policy: Policy | None = None,
) -> dict[str, Any]:
    policy = policy or Policy()
    facts = image_facts(docker, image)
    data_dir = db.parent
    fs = _fs_inventory(data_dir)
    thresholds = _thresholds(fs, policy)
    db_bytes = _db_sizes(db)
    projected = facts["size_bytes"] + db_bytes["database_bytes"] + db_bytes["wal_bytes"] + policy.reserve_bytes
    required = thresholds["host_free_hard_bytes"] + projected
    result = {
        "free_bytes": fs["free_bytes"],
        "required_bytes": required,
        "hard_threshold_bytes": thresholds["host_free_hard_bytes"],
        "projected_peak_bytes": projected,
        "image_bytes": facts["size_bytes"],
        "database_bytes": db_bytes["database_bytes"],
        "wal_bytes": db_bytes["wal_bytes"],
        "reserve_bytes": policy.reserve_bytes,
    }
    if fs["free_bytes"] < required:
        raise StorageError(
            f"disk admission refused: free={fs['free_bytes']} required={required} "
            f"(hard={thresholds['host_free_hard_bytes']} projected={projected})"
        )
    return result


def begin_backup_manifest(
    result: dict[str, Any],
    *,
    backup_dir: Path,
    data_dir: Path,
    previous: dict[str, Any] | None,
    now: datetime | None = None,
) -> tuple[Path, Path]:
    now = now or _now()
    destination = Path(str(result["destination"]))
    if destination.parent.resolve() != backup_dir.resolve():
        raise StorageError("backup destination outside backup_dir")
    state = {
        "current": {
            "image_id": (previous or {}).get("image_id") or "",
            "image_ref": (previous or {}).get("image_ref") or "",
            "version": (previous or {}).get("version") or "",
        },
        "rollback": {
            "image_id": (previous or {}).get("image_id") or "",
            "image_ref": (previous or {}).get("image_ref") or "",
        },
    }
    manifest = _base_manifest(
        result,
        backup_file=destination.name,
        source="deploy",
        state=state,
        data_dir=data_dir,
        now=now,
        deployment_status="pending",
    )
    manifest_path = write_manifest(destination, manifest)
    return destination, manifest_path


def finalize_backup_manifest(
    manifest_path: Path,
    *,
    status: str,
    new_image: dict[str, Any] | None,
    new_revision: str | None,
) -> dict[str, Any]:
    manifest = _read_json_file(manifest_path, max_bytes=256 * 1024)
    if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMA:
        raise StorageError("manifest invalid while finalizing")
    manifest["deployment_status"] = status
    manifest["deployed_at"] = _iso(_now()) if status == "deployed" else None
    if new_image:
        manifest["new_image_id"] = str(new_image.get("id") or "")
        manifest["new_image_ref"] = str(new_image.get("ref") or "")
        manifest["new_version"] = str(new_image.get("version") or "")
    if status == "deployed" and new_revision and manifest.get("revision") != new_revision:
        manifest["migration_checkpoint"] = True
    _atomic_write_json(manifest_path, manifest, mode=0o600)
    return manifest


def record_deployment_state(
    state_path: Path,
    *,
    new_image: dict[str, Any],
    previous: dict[str, Any] | None,
    new_revision: str | None,
    backup_file: str,
) -> dict[str, Any]:
    state = _read_state(state_path)
    previous_verified = bool(
        previous
        and previous.get("image_id")
        and previous.get("title") == "tg-copy"
        and previous.get("revision")
        and previous.get("version")
        and previous.get("state") == "running"
        and previous.get("health") in ("healthy", "none")
        and previous.get("image_id") != new_image.get("id")
    )
    rollback = state.get("rollback") or {}
    if previous_verified:
        rollback = {
            "image_id": previous.get("image_id"),
            "image_ref": previous.get("image_ref"),
            "version": previous.get("version"),
            "revision": previous.get("revision"),
            "verified_at": _iso(_now()),
        }
    state = {
        "schema": STATE_SCHEMA,
        "updated_at": _iso(_now()),
        "current": {
            "image_id": new_image.get("id") or "",
            "image_ref": new_image.get("ref") or "",
            "version": new_image.get("version") or "",
            "revision": new_image.get("revision") or new_revision or "",
        },
        "rollback": rollback,
        "last_deployment": {
            "at": _iso(_now()),
            "backup_file": backup_file,
            "status": "deployed",
        },
    }
    _write_state(state_path, state)
    return state


def _collect(
    *,
    docker: Any,
    compose: Path,
    service: str,
    db: Path,
    backup_dir: Path,
    data_dir: Path,
    policy: Policy,
    now: datetime,
    verify_hash: bool,
) -> dict[str, Any]:
    runtime_dir = data_dir / "runtime"
    cache_dir = data_dir / "cache" / "library"
    inv = inspect_docker(docker, compose, service)
    state_path = runtime_dir / "storage-state.json"
    state = _read_state(state_path)
    backups = scan_backups(backup_dir, policy, verify_hash=verify_hash)
    fs = _fs_inventory(data_dir)
    cache_bytes, cache_complete = _dir_size(cache_dir)
    cache_safe = _safe_dir(cache_dir) if cache_dir.exists() else True
    app_logs_bytes, app_logs_complete = _dir_size(data_dir / "logs")
    log_cfg = inv.current_log_config
    log_info = _log_compliance(log_cfg, policy)
    container_log_bytes = 0
    if inv.current_log_path:
        try:
            st = os.lstat(inv.current_log_path)
            if stat.S_ISREG(st.st_mode):
                container_log_bytes = st.st_size
        except OSError:
            container_log_bytes = 0
    staging = _scan_staging(backup_dir, runtime_dir, policy, now)
    audit_path = runtime_dir / "storage-audit.json"
    audit_bytes = 0
    try:
        st = os.lstat(audit_path)
        if stat.S_ISREG(st.st_mode):
            audit_bytes = st.st_size
    except OSError:
        pass
    return {
        "now": now,
        "runtime_dir": runtime_dir,
        "state_path": state_path,
        "audit_path": audit_path,
        "cache_dir": cache_dir,
        "cache_bytes": cache_bytes,
        "cache_complete": cache_complete,
        "cache_safe": cache_safe,
        "inv": inv,
        "state": state,
        "backups": backups,
        "fs": fs,
        "thresholds": _thresholds(fs, policy),
        "app_logs_bytes": app_logs_bytes,
        "app_logs_complete": app_logs_complete,
        "container_log_bytes": container_log_bytes,
        "log_info": log_info,
        "staging": staging,
        "audit_bytes": audit_bytes,
        "db_sizes": _db_sizes(db),
        "revision": current_revision(db),
        "secret": _secret_key_info(data_dir),
    }


def _plan(ctx: dict[str, Any], policy: Policy) -> dict[str, Any]:
    inv: DockerInventory = ctx["inv"]
    image_plan = classify_images(inv, ctx["state"], policy)
    backups = ctx["backups"]
    verified_count = len(backups["verified"])
    need_restore = max(0, policy.backup_min_restore_sets - verified_count)
    backup_plan = plan_backup_removals(
        backups, state=ctx["state"], policy=policy, current_revision=ctx["revision"]
    )
    return {
        "images": image_plan,
        "backups": backup_plan,
        "create_restore_sets": need_restore,
        "staging_files": ctx["staging"]["files"],
        "cache": {"bytes": ctx["cache_bytes"], "budget_bytes": policy.cache_soft_bytes, "action": "report_only"},
    }


def _execute_plan(
    *,
    ctx: dict[str, Any],
    plan: dict[str, Any],
    policy: Policy,
    docker: Any,
    db: Path,
    backup_dir: Path,
    data_dir: Path,
    now: datetime,
) -> dict[str, Any]:
    summary = {
        "created_backup_sets": 0,
        "removed_backup_sets": 0,
        "removed_images": 0,
        "removed_temp_files": 0,
        "reclaimed_bytes_estimate": 0,
        "errors": [],
        "refused_images": [],
    }
    state = ctx["state"]
    create_failed = False
    for _ in range(plan["create_restore_sets"]):
        try:
            create_backup_set(
                db=db,
                backup_dir=backup_dir,
                data_dir=data_dir,
                source="maintenance",
                state=state,
                policy=policy,
                now=now,
                deployment_status="verified",
            )
            summary["created_backup_sets"] += 1
        except Exception as exc:
            create_failed = True
            summary["errors"].append(f"backup_create_failed: {str(exc)[:160]}")
            break
    if create_failed:
        summary["backup_create_failed"] = True

    # A failed backup creation never licenses deleting an older complete set.
    removal_plan = {"remove": []}
    if not create_failed:
        backups = scan_backups(backup_dir, policy, verify_hash=True)
        removal_plan = plan_backup_removals(
            backups, state=state, policy=policy, current_revision=ctx["revision"]
        )
    for item in removal_plan["remove"]:
        try:
            manifest_path = _manifest_path(item["path"])
            manifest = _read_json_file(manifest_path, max_bytes=256 * 1024)
            ok, why = _verify_manifest(item["path"], manifest)
            if not ok:
                summary["errors"].append(f"backup_reverify_failed: {item['name']}: {why}")
                continue
            fresh = scan_backups(backup_dir, policy, verify_hash=False)
            fresh_plan = plan_backup_removals(
                fresh, state=state, policy=policy, current_revision=ctx["revision"]
            )
            if item["name"] not in {x["name"] for x in fresh_plan["remove"]}:
                continue
            expected = {"inode": item["inode"], "mtime_ns": item["mtime_ns"], "bytes": item["bytes"]}
            if not _safe_unlink_dir(backup_dir, item["name"], expected):
                continue
            _safe_unlink_dir(backup_dir, manifest_path.name)
            for suffix in ("-wal", "-shm"):
                _safe_unlink_dir(backup_dir, item["name"] + suffix)
            summary["removed_backup_sets"] += 1
            summary["reclaimed_bytes_estimate"] += item["bytes"]
        except Exception as exc:
            summary["errors"].append(f"backup_remove_failed: {item['name']}: {str(exc)[:160]}")

    # Images: re-inventory right before each removal and re-check protection.
    for image_id in plan["images"]["remove"]:
        try:
            fresh_inv = inspect_docker(docker, None, policy.service)
            fresh_plan = classify_images(fresh_inv, state, policy)
            if image_id not in fresh_plan["remove"]:
                continue
            info = fresh_inv.images.get(image_id)
            if info is None:
                continue
            if not all(tag.startswith(f"{policy.service}:") for tag in info.tags) or not _image_identity_valid(
                info, policy.service
            ):
                continue
            rc, _stdout, stderr = docker.run_result(["image", "rm", image_id])
            if rc == 0:
                summary["removed_images"] += 1
                summary["reclaimed_bytes_estimate"] += info.unique_bytes
            else:
                summary["refused_images"].append(image_id[:19])
                summary["errors"].append(f"image_remove_refused: {image_id[:19]}: {stderr.strip()[:120]}")
        except Exception as exc:
            summary["errors"].append(f"image_remove_failed: {image_id[:19]}: {str(exc)[:120]}")

    for item in ctx["staging"]["files"]:
        try:
            directory = Path(item["dir"])
            if not _safe_dir(directory):
                continue
            if _safe_unlink_dir(directory, item["name"], item):
                summary["removed_temp_files"] += 1
                summary["reclaimed_bytes_estimate"] += item["bytes"]
        except Exception as exc:
            summary["errors"].append(f"temp_remove_failed: {item['name']}: {str(exc)[:120]}")
    return summary


def _build_status(
    ctx: dict[str, Any],
    *,
    policy: Policy,
    apply: bool,
    last_run: dict[str, Any] | None,
    blocked_extra: list[str],
    warnings_extra: list[str],
) -> dict[str, Any]:
    inv: DockerInventory = ctx["inv"]
    backups = ctx["backups"]
    fs = ctx["fs"]
    thresholds = ctx["thresholds"]
    state = ctx["state"]
    image_plan = classify_images(inv, state, policy)
    tgcopy_ids = image_plan["tgcopy_ids"]
    protected = image_plan["protected"]
    unknown_identity = sum(1 for i in tgcopy_ids if "unknown_identity" in protected.get(i, []))
    unique_bytes = sum(inv.images[i].unique_bytes for i in tgcopy_ids)
    virtual_bytes = sum(inv.images[i].size_bytes for i in tgcopy_ids)
    logs_total = ctx["container_log_bytes"] + ctx["app_logs_bytes"]
    managed_total = (
        unique_bytes
        + backups["total_bytes"]
        + ctx["cache_bytes"]
        + logs_total
        + ctx["staging"]["bytes"]
        + ctx["audit_bytes"]
    )
    verified = backups["verified"]
    deployment_sets = sum(
        1 for item in verified if (item.get("manifest") or {}).get("deployment_status") == "deployed"
    )
    pending_sets = sum(1 for item in backups["sets"] if item["kind"] == "pending")
    failed_sets = sum(1 for item in backups["sets"] if item["kind"] == "failed")
    invalid_sets = sum(1 for item in backups["sets"] if item["kind"] == "invalid")

    blocked: list[str] = list(blocked_extra)
    warnings: list[str] = list(warnings_extra)
    partial: list[str] = []
    if fs["free_bytes"] < thresholds["host_free_hard_bytes"]:
        blocked.append("host_free_below_hard")
    elif fs["free_bytes"] < thresholds["host_free_warn_bytes"]:
        warnings.append("host_free_below_warn")
    if managed_total > policy.managed_overhead_soft_bytes:
        warnings.append("managed_overhead_over_budget")
    if backups["managed_bytes"] > policy.backup_soft_bytes:
        warnings.append("backup_budget_over_budget")
    if ctx["cache_safe"] and ctx["cache_bytes"] > policy.cache_soft_bytes:
        warnings.append("cache_over_budget")
    if not ctx["cache_safe"] or not ctx["cache_complete"]:
        partial.append("cache_invalid")
    log_info = ctx["log_info"]
    if not log_info["known"]:
        partial.append("container_log_unknown")
    elif not log_info["compliant"]:
        warnings.append("log_config_noncompliant")
    if not inv.available:
        partial.append("docker_unavailable")
    if not ctx["backups"]["scan_complete"]:
        partial.append("backup_scan_incomplete")
    if not ctx["staging"]["complete"]:
        partial.append("staging_scan_incomplete")
    if not ctx["app_logs_complete"]:
        partial.append("app_logs_incomplete")
    if len(verified) < policy.backup_min_restore_sets:
        warnings.append("backup_sets_below_minimum")
    if inv.available and len(tgcopy_ids) > policy.images_keep:
        warnings.append("images_over_target")
    if ctx["secret"][0] and ctx["secret"][1] not in ("0600", "0400"):
        warnings.append("secret_key_mode_weak")
    if not ctx["secret"][0]:
        warnings.append("secret_key_missing")
    reasons = list(dict.fromkeys(blocked + warnings))
    status = "blocked" if blocked else "warn" if warnings else "normal"
    return {
        "schema": STATUS_SCHEMA,
        "policy_version": POLICY_VERSION,
        "generated_at": _iso(ctx["now"]),
        "status": status,
        "complete": not partial,
        "partial_reasons": partial,
        "reasons": reasons,
        "thresholds": thresholds,
        "filesystem": fs,
        "managed": {
            "total_bytes": managed_total,
            "images": {
                "available": inv.available,
                "count": len(tgcopy_ids) if inv.available else None,
                "target": policy.images_keep,
                "unique_bytes": unique_bytes if inv.available else None,
                "virtual_bytes": virtual_bytes if inv.available else None,
                "protected_count": len([i for i in tgcopy_ids if i in protected]),
                "unknown_identity_count": unknown_identity,
                "containers": len(inv.containers) if inv.available else None,
            },
            "backups": {
                "verified_sets": len(verified),
                "deployment_sets": deployment_sets,
                "pending_sets": pending_sets,
                "failed_sets": failed_sets,
                "invalid_sets": invalid_sets,
                "legacy_sets": backups["legacy_sets"],
                "legacy_bytes": backups["legacy_bytes"],
                "managed_bytes": backups["managed_bytes"],
                "total_bytes": backups["total_bytes"],
                "budget_bytes": policy.backup_soft_bytes,
                "keep": policy.backup_keep,
                "min_restore_sets": policy.backup_min_restore_sets,
            },
            "cache": {
                "bytes": ctx["cache_bytes"],
                "budget_bytes": policy.cache_soft_bytes,
                "managed_by_app": True,
            },
            "logs": {
                "container_bytes": ctx["container_log_bytes"],
                "app_bytes": ctx["app_logs_bytes"],
                "total_bytes": logs_total,
                "driver": log_info["driver"],
                "max_size": log_info["max_size"],
                "max_file": str(log_info["max_file"]) if log_info["max_file"] is not None else None,
                "compliant": log_info["compliant"],
            },
            "staging": {"bytes": ctx["staging"]["bytes"], "files": len(ctx["staging"]["files"])},
            "audit": {"bytes": ctx["audit_bytes"]},
        },
        "persistent": {
            "database_bytes": ctx["db_sizes"]["database_bytes"],
            "wal_bytes": ctx["db_sizes"]["wal_bytes"],
            "shm_bytes": ctx["db_sizes"]["shm_bytes"],
            "total_bytes": sum(ctx["db_sizes"].values()),
            "secret_key_present": ctx["secret"][0],
            "secret_key_mode": ctx["secret"][1],
            "media_measured": False,
        },
        "pending_confirmation": {
            "legacy_backup_sets": backups["legacy_sets"],
            "legacy_backup_bytes": backups["legacy_bytes"],
            "reason": "legacy_backups_without_manifest",
        },
        "last_run": last_run,
    }


def _audit_entry(
    *,
    now: datetime,
    mode: str,
    apply: bool,
    status: dict[str, Any],
    summary: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "at": _iso(now),
        "mode": mode,
        "applied": apply,
        "status": status["status"],
        "complete": status["complete"],
        "reasons": status["reasons"][:10],
        "partial_reasons": status["partial_reasons"][:10],
        "reclaimed_bytes": int((summary or {}).get("reclaimed_bytes_estimate") or 0),
        "removed_images": int((summary or {}).get("removed_images") or 0),
        "removed_backup_sets": int((summary or {}).get("removed_backup_sets") or 0),
        "created_backup_sets": int((summary or {}).get("created_backup_sets") or 0),
        "removed_temp_files": int((summary or {}).get("removed_temp_files") or 0),
        "error_count": len((summary or {}).get("errors") or []),
        "managed_total_bytes": status["managed"]["total_bytes"],
        "free_bytes": status["filesystem"]["free_bytes"],
    }


def _write_audit(path: Path, entry: dict[str, Any], policy: Policy, gid: int | None) -> None:
    history: list[dict[str, Any]] = []
    if os.path.lexists(path):
        try:
            existing = _read_json_file(path, max_bytes=policy.audit_max_bytes)
            if isinstance(existing, dict) and existing.get("schema") == AUDIT_SCHEMA:
                history = [item for item in (existing.get("history") or []) if isinstance(item, dict)]
        except (StorageError, OSError, ValueError, json.JSONDecodeError):
            history = []
    history.append(entry)
    history = history[-policy.audit_max_entries :]
    while True:
        payload = {"schema": AUDIT_SCHEMA, "updated_at": entry["at"], "last": entry, "history": history}
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(data) <= policy.audit_max_bytes or len(history) <= 1:
            break
        history.pop(0)
    _atomic_write_json(path, payload, mode=0o640, gid=gid, max_bytes=policy.audit_max_bytes)


def run_maintenance(
    *,
    compose: Path,
    db: Path,
    backup_dir: Path,
    data_dir: Path | None = None,
    mode: str = "daily",
    apply: bool = False,
    service: str | None = None,
    policy: Policy | None = None,
    docker: Any = None,
    now: datetime | None = None,
    lock_held: bool = False,
) -> dict[str, Any]:
    policy = policy or Policy()
    service = service or policy.service
    data_dir = data_dir or db.parent
    docker = docker or Docker()
    now = now or _now()
    backup_dir = Path(backup_dir)
    data_dir = Path(data_dir)
    runtime_dir = data_dir / "runtime"
    status_path = runtime_dir / "storage-status.json"
    audit_path = runtime_dir / "storage-audit.json"
    lock_path = backup_dir / LOCK_NAME
    lock_handle = None
    if apply and not lock_held:
        backup_dir.mkdir(parents=True, exist_ok=True)
        lock_handle = lock_path.open("a+")
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_handle.close()
            return {
                "ok": False,
                "locked": True,
                "apply": True,
                "mode": mode,
                "error": "another deployment or maintenance holds the lock",
            }
    try:
        ctx = _collect(
            docker=docker,
            compose=compose,
            service=service,
            db=db,
            backup_dir=backup_dir,
            data_dir=data_dir,
            policy=policy,
            now=now,
            verify_hash=True,
        )
        plan = _plan(ctx, policy)
        if not apply:
            previous_last = None
            if os.path.lexists(audit_path):
                try:
                    audit = _read_json_file(audit_path, max_bytes=policy.audit_max_bytes)
                    previous_last = audit.get("last") if isinstance(audit, dict) else None
                except (StorageError, OSError, ValueError, json.JSONDecodeError):
                    previous_last = None
            status = _build_status(
                ctx, policy=policy, apply=False, last_run=previous_last, blocked_extra=[], warnings_extra=[]
            )
            return {
                "ok": True,
                "locked": False,
                "apply": False,
                "mode": mode,
                "plan": {
                    "remove_images": [
                        {
                            "id": image_id,
                            "tags": ctx["inv"].images[image_id].tags,
                            "unique_bytes": ctx["inv"].images[image_id].unique_bytes,
                        }
                        for image_id in plan["images"]["remove"]
                    ],
                    "create_restore_sets": plan["create_restore_sets"],
                    "remove_backup_sets": [item["name"] for item in plan["backups"]["remove"]],
                    "remove_temp_files": [item["name"] for item in plan["staging_files"]],
                    "cache_action": "report_only",
                },
                "status": status,
            }

        before_fs = ctx["fs"]
        summary = _execute_plan(
            ctx=ctx,
            plan=plan,
            policy=policy,
            docker=docker,
            db=db,
            backup_dir=backup_dir,
            data_dir=data_dir,
            now=now,
        )
        after = _collect(
            docker=docker,
            compose=compose,
            service=service,
            db=db,
            backup_dir=backup_dir,
            data_dir=data_dir,
            policy=policy,
            now=_now(),
            verify_hash=True,
        )
        reclaimed = max(0, after["fs"]["free_bytes"] - before_fs["free_bytes"])
        summary["reclaimed_bytes"] = reclaimed
        blocked_extra: list[str] = []
        if summary.get("backup_create_failed"):
            blocked_extra.append("backup_create_failed")
        if not db.is_file():
            blocked_extra.append("database_missing")
        if not after["inv"].available:
            blocked_extra.append("docker_unavailable")
        # Build status first without last_run, then attach the audit entry.
        status = _build_status(
            after,
            policy=policy,
            apply=True,
            last_run=None,
            blocked_extra=blocked_extra,
            warnings_extra=[],
        )
        entry = _audit_entry(now=now, mode=mode, apply=True, status=status, summary=summary)
        status["last_run"] = {
            "at": entry["at"],
            "mode": entry["mode"],
            "applied": True,
            "status": entry["status"],
            "reclaimed_bytes": entry["reclaimed_bytes"],
            "removed_images": entry["removed_images"],
            "removed_backup_sets": entry["removed_backup_sets"],
            "created_backup_sets": entry["created_backup_sets"],
            "removed_temp_files": entry["removed_temp_files"],
        }
        try:
            gid = os.stat(runtime_dir).st_gid
        except OSError:
            gid = None
        _atomic_write_json(status_path, status, mode=0o640, gid=gid, max_bytes=policy.status_max_bytes)
        _write_audit(audit_path, entry, policy, gid)
        return {
            "ok": not blocked_extra,
            "locked": False,
            "apply": True,
            "mode": mode,
            "summary": summary,
            "status": status,
            "status_path": str(status_path),
        }
    finally:
        if lock_handle is not None:
            try:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)
            finally:
                lock_handle.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="tg-copy storage lifecycle maintenance (dry-run by default)")
    parser.add_argument("--compose", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--mode", choices=("daily", "post-deploy", "manual"), default="daily")
    parser.add_argument("--apply", action="store_true", help="perform the planned actions; default is a read-only plan")
    parser.add_argument("--service")
    parser.add_argument("--policy", type=Path)
    args = parser.parse_args(argv)
    try:
        policy = Policy.load(args.policy)
        result = run_maintenance(
            compose=args.compose,
            db=args.db,
            backup_dir=args.backup_dir,
            data_dir=args.data_dir,
            mode=args.mode,
            apply=args.apply,
            service=args.service,
            policy=policy,
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    if result.get("locked"):
        return 3
    return 0 if result.get("ok") else 3


if __name__ == "__main__":
    raise SystemExit(main())
