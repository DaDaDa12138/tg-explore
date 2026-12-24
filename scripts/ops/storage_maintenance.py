#!/usr/bin/env python3
"""Host-side storage lifecycle governance for tg-copy.

The application container never talks to Docker and never deletes host files.
This operator-side component inventories disk usage, plans retention, and applies
exact, allowlisted actions under the same lock as deployments. Dry-run is the
default; only --apply (or the post-deploy hook) changes anything.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import sys
import uuid
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backup_sqlite
import storage_ledger

SCHEMA_VERSION = 1
STATUS_SCHEMA = "tgcopy-storage-status-1"
AUDIT_SCHEMA = "tgcopy-storage-audit-1"
STATE_SCHEMA = "tgcopy-storage-state-1"
MANIFEST_SCHEMA_V2 = "tgcopy-backup-set-2"
MANIFEST_SCHEMA_V1 = "tgcopy-backup-set-1"
MANIFEST_SCHEMA = MANIFEST_SCHEMA_V2
MANIFEST_SCHEMAS = (MANIFEST_SCHEMA_V2, MANIFEST_SCHEMA_V1)
POLICY_VERSION = "storage-policy-069"
LOCK_NAME = ".deploy.lock"
MANIFEST_SUFFIX = ".manifest.json"
APP_BACKUP_RE = re.compile(r"^tgcopy-\d{8}-\d{6}\.db$")
SECRET_HEX_RE = re.compile(r"^[0-9a-f]{96}$")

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

    def __post_init__(self) -> None:
        def integer(name: str, *, minimum: int, maximum: int | None = None) -> None:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise StorageError(f"policy {name} must be an integer")
            if value < minimum or (maximum is not None and value > maximum):
                raise StorageError(f"policy {name} is outside its allowed range")

        def number(name: str, *, minimum: float, maximum: float | None = None) -> float:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise StorageError(f"policy {name} must be a finite number")
            value = float(value)
            if value < minimum or (maximum is not None and value > maximum):
                raise StorageError(f"policy {name} is outside its allowed range")
            object.__setattr__(self, name, value)
            return value

        if not isinstance(self.service, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,62}", self.service):
            raise StorageError("policy service must be a non-empty container service name")
        integer("images_keep", minimum=1, maximum=32)
        integer("backup_keep", minimum=1, maximum=100)
        integer("backup_min_restore_sets", minimum=0, maximum=100)
        if self.backup_keep < self.backup_min_restore_sets:
            raise StorageError("policy backup_keep must be >= backup_min_restore_sets")
        warn_ratio = number("host_free_warn_ratio", minimum=0.0, maximum=1.0)
        hard_ratio = number("host_free_hard_ratio", minimum=0.0, maximum=1.0)
        if hard_ratio > warn_ratio:
            raise StorageError("policy host_free_hard_ratio must be <= host_free_warn_ratio")
        integer("host_free_warn_min_bytes", minimum=0)
        integer("host_free_hard_min_bytes", minimum=0)
        for name in (
            "managed_overhead_soft_bytes",
            "backup_soft_bytes",
            "cache_soft_bytes",
            "audit_max_bytes",
            "status_max_bytes",
            "staging_max_age_seconds",
            "temp_backup_max_age_seconds",
        ):
            integer(name, minimum=1)
        if self.status_max_bytes < 4096 or self.status_max_bytes > MIB:
            raise StorageError("policy status_max_bytes is outside its allowed range")
        if self.audit_max_bytes > 64 * MIB:
            raise StorageError("policy audit_max_bytes is outside its allowed range")
        integer("log_max_file", minimum=1, maximum=32)
        if not isinstance(self.log_max_size, str) or not re.fullmatch(r"[1-9][0-9]*[kmg]", self.log_max_size):
            raise StorageError("policy log_max_size must look like 10m")
        integer("audit_max_entries", minimum=1, maximum=1000)
        integer("reserve_bytes", minimum=0)
        for name in ("pinned_images", "pinned_backups"):
            values = getattr(self, name)
            if not isinstance(values, tuple) or any(not isinstance(v, str) or not v for v in values):
                raise StorageError(f"policy {name} must be a tuple of non-empty strings")
        if self.backup_soft_bytes > self.managed_overhead_soft_bytes:
            # A smaller overall soft budget than its backup component is contradictory.
            raise StorageError("policy backup_soft_bytes must be <= managed_overhead_soft_bytes")

    @classmethod
    def load(cls, path: Path | None) -> "Policy":
        if path is None:
            return cls()
        path = Path(path)
        try:
            st = os.lstat(path)
        except OSError as exc:
            raise StorageError(f"policy file unavailable: {exc}") from exc
        if not stat.S_ISREG(st.st_mode):
            raise StorageError("policy file must be a regular file")
        if st.st_size > 64 * 1024:
            raise StorageError("policy file is too large")
        try:
            raw = json.loads(_read_small_text(path, 64 * 1024))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise StorageError(f"policy file is not valid JSON: {exc}") from exc
        if not isinstance(raw, dict):
            raise StorageError("policy must be a JSON object")
        known = {item.name for item in fields(cls)}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise StorageError(f"unknown policy keys: {unknown}")
        for key in ("pinned_images", "pinned_backups"):
            if key in raw:
                value = raw[key]
                if not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value):
                    raise StorageError(f"policy {key} must be a list of non-empty strings")
                raw[key] = tuple(value)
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


def _compose_service_span(lines: list[str], service: str) -> tuple[int, int] | None:
    in_services = False
    start = None
    service_indent = 0
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if not in_services:
            if indent == 0 and stripped == "services:":
                in_services = True
            continue
        if indent == 0:
            break
        if start is None:
            match = re.match(r"^(\s+)([A-Za-z0-9_.-]+):\s*(?:#.*)?$", line)
            if match and match.group(2) == service:
                start = idx
                service_indent = len(match.group(1))
            continue
        if indent <= service_indent:
            return start, idx
    if start is not None:
        return start, len(lines)
    return None


def _compose_service_image(text: str, service: str) -> str | None:
    lines = text.splitlines()
    span = _compose_service_span(lines, service)
    if span is None:
        return None
    start, end = span
    service_indent = len(lines[start]) - len(lines[start].lstrip(" "))
    for line in lines[start + 1 : end]:
        match = re.match(r"^(\s+)image:\s*(.*?)\s*(?:#.*)?$", line)
        if not match or len(match.group(1)) <= service_indent:
            continue
        value = match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        return value
    return None


def _pin_compose_image(text: str, service: str, image: str) -> str:
    """Rewrite the service image line to a full immutable image ID.

    The restore copy must describe the deployment the backup was taken from,
    not whatever the operator switched the live compose file to afterwards.
    """
    lines = text.splitlines()
    span = _compose_service_span(lines, service)
    if span is None:
        raise StorageError(f"compose service not found while pinning: {service}")
    start, end = span
    service_indent = len(lines[start]) - len(lines[start].lstrip(" "))
    for idx in range(start + 1, end):
        match = re.match(r"^(\s+)image:\s*(.*?)\s*(?:#.*)?$", lines[idx])
        if not match or len(match.group(1)) <= service_indent:
            continue
        lines[idx] = f'{match.group(1)}image: "{image}"'
        pinned = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
        if _compose_service_image(pinned, service) != image:
            raise StorageError("compose image pin verification failed")
        return pinned
    raise StorageError(f"compose service image not found while pinning: {service}")


def _fernet_token_valid(secret: str, token: str) -> bool:
    """Verify a Fernet token HMAC with the project secret (no decryption)."""
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
    except Exception:
        return False
    if len(raw) < 73 or raw[0] != 0x80:
        return False
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    # Fernet splits the 32-byte key: signing key is the first 16 bytes.
    expected = hmac.new(digest[:16], raw[:-32], hashlib.sha256).digest()
    return hmac.compare_digest(expected, raw[-32:])


def _verify_secret_pairing(db_path: Path, secret_text: str) -> tuple[str, str]:
    """Prove the restore secret can decrypt the backup's encrypted material.

    Returns (state, reason): ok | unproven | mismatch | unavailable.
    """
    try:
        uri = "file:" + db_path.as_posix().replace("?", "%3f").replace("#", "%23") + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return "unavailable", "database_open_failed"
    try:
        try:
            rows = conn.execute(
                "SELECT session_enc FROM accounts WHERE session_enc IS NOT NULL AND session_enc != '' LIMIT 50"
            ).fetchall()
        except sqlite3.Error:
            return "unproven", "accounts_table_missing"
        tokens = [str(row[0]) for row in rows if row and row[0]]
        if not tokens:
            return "unproven", "no_encrypted_material"
        for token in tokens:
            if _fernet_token_valid(secret_text, token):
                return "ok", "fernet_hmac_match"
        return "mismatch", "fernet_hmac_mismatch"
    finally:
        conn.close()


def _verify_materials(
    backup_path: Path,
    manifest: dict[str, Any],
    *,
    docker: Any = None,
    service: str = "tg-copy",
) -> dict[str, Any]:
    """Material verification: DB + secret + compose + image of one deployment.

    DB integrity alone is "db_verified". "material_verified" requires the
    restore copy's secret to pair with the backup's encrypted material, the
    restore compose to pin the exact source image, and that image to be
    locally present with matching OCI labels.
    """
    evidence: dict[str, Any] = {
        "secret": {"present": False, "pairing": "unchecked", "reason": ""},
        "compose": {"present": False, "pinned": False, "image": ""},
        "image": {"checked": False, "present": False, "identity": False},
        "rollback": {"checked": False, "present": False, "identity": False},
        "drill": {"status": "not_drilled"},
        "reasons": [],
    }
    reasons: list[str] = evidence["reasons"]
    schema = str(manifest.get("schema") or "")
    if schema != MANIFEST_SCHEMA_V2:
        reasons.append("manifest_schema_legacy")
        return {"status": "db_verified", "evidence": evidence}
    source = manifest.get("source_deployment")
    if not isinstance(source, dict):
        source = {}
    source_id = str(source.get("image_id") or "")
    source_version = str(source.get("version") or "")
    source_revision = str(source.get("revision") or "")
    source_title = str(source.get("title") or "")
    binding = manifest.get("compose_binding")
    if not isinstance(binding, dict):
        binding = {}
    hard_failure = False

    # --- secret copy: format + pairing with the backup's encrypted rows ---
    secret_name = str(manifest.get("secret_copy_file") or "")
    secret_ok = False
    if not secret_name:
        reasons.append("secret_copy_missing")
    else:
        secret_path = backup_path.with_name(secret_name)
        try:
            st = os.lstat(secret_path)
            secret_text = _read_small_text(secret_path, 4096).strip()
            evidence["secret"]["present"] = True
            evidence["secret"]["mode"] = f"{stat.S_IMODE(st.st_mode):04o}"
            if not SECRET_HEX_RE.fullmatch(secret_text):
                reasons.append("secret_format_invalid")
                hard_failure = True
            else:
                state, why = _verify_secret_pairing(backup_path, secret_text)
                evidence["secret"]["pairing"] = state
                evidence["secret"]["reason"] = why
                if state == "ok":
                    secret_ok = True
                elif state == "mismatch":
                    reasons.append("secret_pairing_mismatch")
                    hard_failure = True
                else:
                    reasons.append(f"secret_pairing_{state}")
        except (OSError, StorageError) as exc:
            reasons.append(f"secret_copy_unreadable: {type(exc).__name__}")

    # --- compose copy: pins the exact source image ID ---
    compose_name = str(manifest.get("compose_copy_file") or "")
    compose_ok = False
    if not compose_name:
        reasons.append("compose_copy_missing")
    else:
        compose_path = backup_path.with_name(compose_name)
        try:
            compose_text = _read_small_text(compose_path, 2 * 1024 * 1024)
            evidence["compose"]["present"] = True
            image_line = _compose_service_image(compose_text, service)
            evidence["compose"]["image"] = image_line or ""
            if image_line is None:
                reasons.append("compose_service_missing")
                hard_failure = True
            elif source_id and image_line == source_id:
                compose_ok = True
                evidence["compose"]["pinned"] = True
            elif source_id and image_line == str(source.get("image_ref") or ""):
                reasons.append("compose_not_pinned")
            elif binding.get("image_id") and image_line == str(binding.get("image_id")):
                compose_ok = True
                evidence["compose"]["pinned"] = True
            else:
                reasons.append("compose_image_mismatch")
                hard_failure = True
            if binding.get("compose_sha256") and str(manifest.get("compose_copy_sha256") or "") != str(binding.get("compose_sha256")):
                reasons.append("compose_binding_sha_mismatch")
                hard_failure = True
        except (OSError, StorageError) as exc:
            reasons.append(f"compose_copy_unreadable: {type(exc).__name__}")

    # --- source deployment claims ---
    source_complete = bool(
        source_id.startswith("sha256:")
        and source_version
        and source_revision
        and source_title == service
    )
    if not source_complete:
        reasons.append("source_deployment_incomplete")
    if not str(manifest.get("restore_set_id") or ""):
        reasons.append("restore_set_id_missing")
        hard_failure = True

    # --- image availability evidence (local immutable ID, identity verified) ---
    image_ok = False
    if docker is None:
        reasons.append("image_availability_unchecked")
    elif not source_id:
        reasons.append("image_availability_no_id")
    else:
        evidence["image"]["checked"] = True
        try:
            items = json.loads(docker.run(["image", "inspect", source_id]))
            if isinstance(items, list) and len(items) == 1:
                item = items[0]
                labels = ((item.get("Config") or {}).get("Labels") or {}) or {}
                identity = (
                    str(item.get("Id") or "") == source_id
                    and labels.get("org.opencontainers.image.title") == service
                    and labels.get("org.opencontainers.image.version") == source_version
                    and labels.get("org.opencontainers.image.revision") == source_revision
                )
                evidence["image"]["present"] = True
                evidence["image"]["identity"] = identity
                if identity:
                    image_ok = True
                else:
                    reasons.append("image_identity_mismatch")
                    hard_failure = True
            else:
                reasons.append("image_missing")
        except (DockerError, ValueError, json.JSONDecodeError):
            reasons.append("image_missing")

    # --- rollback target: a claimed rollback image must exist and match ---
    target = manifest.get("target_rollback")
    if not isinstance(target, dict):
        target = {}
    rollback_id = str(target.get("image_id") or "")
    if rollback_id and rollback_id != source_id:
        if docker is None:
            reasons.append("target_rollback_unchecked")
        else:
            evidence["rollback"]["checked"] = True
            try:
                items = json.loads(docker.run(["image", "inspect", rollback_id]))
                if isinstance(items, list) and len(items) == 1:
                    item = items[0]
                    labels = ((item.get("Config") or {}).get("Labels") or {}) or {}
                    identity = (
                        str(item.get("Id") or "") == rollback_id
                        and labels.get("org.opencontainers.image.title") == service
                        and str(labels.get("org.opencontainers.image.version") or "") == str(target.get("version") or "")
                        and str(labels.get("org.opencontainers.image.revision") or "") == str(target.get("revision") or "")
                    )
                    evidence["rollback"]["present"] = True
                    evidence["rollback"]["identity"] = identity
                    if identity:
                        evidence["rollback"]["verified"] = True
                    else:
                        reasons.append("target_rollback_identity_mismatch")
                        hard_failure = True
                else:
                    reasons.append("target_rollback_unavailable")
                    hard_failure = True
            except (DockerError, ValueError, json.JSONDecodeError):
                reasons.append("target_rollback_unavailable")
                hard_failure = True

    drill = manifest.get("restore_drill")
    if isinstance(drill, dict) and str(drill.get("status") or "") in ("drilled", "verified") and drill.get("at"):
        evidence["drill"] = {"status": "verified", "at": drill.get("at"), "producer": drill.get("producer") or ""}

    if hard_failure:
        return {"status": "failed", "evidence": evidence}
    if secret_ok and compose_ok and image_ok and source_complete:
        return {"status": "material_verified", "evidence": evidence}
    return {"status": "db_verified", "evidence": evidence}


def _image_identity_valid(info: ImageInfo, service: str) -> bool:
    labels = info.labels
    return (
        labels.get("org.opencontainers.image.title") == service
        and bool(labels.get("org.opencontainers.image.revision"))
        and bool(labels.get("org.opencontainers.image.version"))
    )


def classify_images(
    inv: DockerInventory,
    state: dict[str, Any],
    policy: Policy,
    *,
    restore_source_images: set[str] | None = None,
) -> dict[str, Any]:
    """Classify tg-copy images. Any ledger doubt makes the plan fail closed."""
    protected: dict[str, list[str]] = {}
    tgcopy_ids: list[str] = []
    ledger_issues: list[str] = []

    def protect(image_id: str, reason: str) -> None:
        if image_id and image_id in inv.images:
            protected.setdefault(image_id, [])
            if reason not in protected[image_id]:
                protected[image_id].append(reason)

    if not inv.available:
        return {
            "protected": protected,
            "tgcopy_ids": [],
            "candidates": [],
            "remove": [],
            "ledger_issues": ["docker_unavailable"],
            "delete_allowed": False,
        }

    current_id = None
    if inv.current_container_id:
        for container in inv.containers:
            if container.id == inv.current_container_id:
                current_id = container.image_id
    if not inv.current_container_id or not current_id:
        ledger_issues.append("current_container_unknown")
    if current_id:
        protect(current_id, "current_container")
    for container in inv.containers:
        protect(container.image_id, "container_reference")
    for image_id in _image_refs_to_ids(inv, inv.compose_images):
        protect(image_id, "compose_selected")
    current_state = state.get("current") or {}
    rollback_state = state.get("rollback") or {}
    if not current_state.get("image_id"):
        ledger_issues.append("ledger_missing")
    else:
        ledger_id = str(current_state["image_id"])
        info = inv.images.get(ledger_id)
        if info is None:
            ledger_issues.append("ledger_current_missing")
        elif not _image_identity_valid(info, policy.service):
            ledger_issues.append("ledger_current_identity_invalid")
        else:
            protect(ledger_id, "ledger_current")
            if current_id and current_id != ledger_id:
                ledger_issues.append("current_container_mismatch")
            version = str(current_state.get("version") or "")
            revision = str(current_state.get("revision") or "")
            if version and info.labels.get("org.opencontainers.image.version") != version:
                ledger_issues.append("ledger_current_version_mismatch")
            if revision and info.labels.get("org.opencontainers.image.revision") != revision:
                ledger_issues.append("ledger_current_revision_mismatch")
    if not rollback_state.get("image_id"):
        ledger_issues.append("ledger_rollback_missing")
    else:
        ledger_id = str(rollback_state["image_id"])
        info = inv.images.get(ledger_id)
        if info is None:
            ledger_issues.append("ledger_rollback_missing")
        elif not _image_identity_valid(info, policy.service):
            ledger_issues.append("ledger_rollback_identity_invalid")
        else:
            protect(ledger_id, "verified_rollback")
    for source_id in sorted(restore_source_images or set()):
        if not source_id:
            continue
        if source_id in inv.images:
            protect(source_id, "restore_set_source")
        else:
            ledger_issues.append("restore_set_source_missing")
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
    rollback_verified = (
        bool(rollback_state.get("image_id"))
        and str(rollback_state["image_id"]) in inv.images
        and _image_identity_valid(inv.images[str(rollback_state["image_id"])], policy.service)
    )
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
    if not ledger_issues:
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
        "ledger_issues": ledger_issues,
        "delete_allowed": not ledger_issues,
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


def _read_small_text(path: Path, max_bytes: int) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StorageError(f"not a regular file: {path.name}")
        if st.st_size > max_bytes:
            raise StorageError(f"file too large: {path.name}")
        data = b""
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            data += chunk
            if len(data) > max_bytes:
                raise StorageError(f"file too large: {path.name}")
        return data.decode("utf-8")
    finally:
        os.close(fd)


def _check_private_dir(path: Path) -> None:
    """The state directory must not be replaceable by the unprivileged app."""
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise StorageError(f"state directory missing: {path}") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise StorageError(f"state path is not a directory: {path}")
    if os.path.realpath(path) != str(Path(path).absolute()):
        raise StorageError(f"state path contains a symlink: {path}")
    if st.st_uid != os.geteuid():
        raise StorageError("state directory owner is not the operator")
    if st.st_mode & 0o022:
        raise StorageError("state directory is group/world writable")
    parent = path.parent
    try:
        parent_st = os.lstat(parent)
    except OSError as exc:
        raise StorageError(f"state parent unavailable: {exc}") from exc
    if not stat.S_ISDIR(parent_st.st_mode) or parent_st.st_uid != os.geteuid() or parent_st.st_mode & 0o022:
        raise StorageError("state parent is not a trusted non-writable directory")
    if os.path.realpath(parent) != str(parent.absolute()):
        raise StorageError("state parent contains a symlink")


def _ensure_state_dir(path: Path, *, gid: int | None = None) -> None:
    if not os.path.lexists(path):
        path.mkdir(mode=0o750, parents=False)
        os.chmod(path, 0o750)
        if gid is not None:
            try:
                os.chown(path, -1, gid)
            except PermissionError:
                pass
    _check_private_dir(path)


def _check_trusted_file(path: Path, *, max_bytes: int | None = None) -> os.stat_result:
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        raise StorageError(f"untrusted file type: {path.name}")
    if st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise StorageError(f"untrusted file ownership/mode: {path.name}")
    if st.st_nlink != 1:
        raise StorageError(f"untrusted hardlink count: {path.name}")
    if max_bytes is not None and st.st_size > max_bytes:
        raise StorageError(f"file too large: {path.name}")
    return st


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
    if not path.parent.is_dir():
        raise StorageError(f"target directory missing: {path.parent}")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        mode,
    )
    try:
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write")
                view = view[written:]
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


def _write_restore_copy(source: Path, target: Path, *, max_bytes: int = 2 * 1024 * 1024) -> int:
    st = os.lstat(source)
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        raise StorageError(f"restore source is not a regular file: {source.name}")
    data = source.read_bytes()
    if len(data) > max_bytes:
        raise StorageError(f"restore source too large: {source.name}")
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]
        os.fsync(fd)
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    return len(data)


def _restore_materials(
    backup_path: Path,
    data_dir: Path,
    compose: Path | None,
    *,
    service: str = "tg-copy",
    image_id: str = "",
) -> dict[str, Any]:
    materials: dict[str, Any] = {
        "secret_copy_file": "",
        "secret_copy_bytes": 0,
        "secret_copy_sha256": "",
        "compose_copy_file": "",
        "compose_copy_bytes": 0,
        "compose_copy_sha256": "",
        "compose_binding": {
            "service": service,
            "image_id": image_id,
            "compose_sha256": "",
            "image_pinned": False,
        },
    }
    secret = data_dir / "secret.key"
    if os.path.lexists(secret):
        target = backup_path.with_name(backup_path.name + ".secret.key")
        size = _write_restore_copy(secret, target)
        materials["secret_copy_file"] = target.name
        materials["secret_copy_bytes"] = size
        materials["secret_copy_sha256"] = _sha256(target)
    if compose is not None and compose.is_file():
        raw = compose.read_text(encoding="utf-8")
        if image_id:
            text = _pin_compose_image(raw, service, image_id)
        else:
            text = raw
        data = text.encode("utf-8")
        if len(data) > 2 * 1024 * 1024:
            raise StorageError("compose copy too large")
        target = backup_path.with_name(backup_path.name + ".compose.yml")
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write")
                view = view[written:]
            os.fsync(fd)
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        materials["compose_copy_file"] = target.name
        materials["compose_copy_bytes"] = len(data)
        materials["compose_copy_sha256"] = _sha256(target)
        materials["compose_binding"]["compose_sha256"] = materials["compose_copy_sha256"]
        materials["compose_binding"]["image_pinned"] = bool(image_id)
    return materials


def _restore_set_id(sha256: str, image_id: str) -> str:
    digest = hashlib.sha256(f"{sha256}:{image_id}".encode("utf-8")).hexdigest()
    return "rs-" + digest[:20]


def _deployment_ref(item: dict[str, Any] | None) -> dict[str, str]:
    item = item or {}
    return {
        "image_id": str(item.get("image_id") or ""),
        "image_ref": str(item.get("image_ref") or ""),
        "version": str(item.get("version") or ""),
        "revision": str(item.get("revision") or ""),
        "title": str(item.get("title") or "tg-copy"),
    }


def _base_manifest(
    result: dict[str, Any],
    *,
    backup_file: str,
    source: str,
    state: dict[str, Any],
    data_dir: Path,
    now: datetime,
    deployment_status: str,
    restore_materials: dict[str, Any] | None = None,
    source_deployment: dict[str, Any] | None = None,
    target_rollback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    secret_present, secret_mode = _secret_key_info(data_dir)
    current = source_deployment if source_deployment is not None else (state.get("current") or {})
    rollback = target_rollback if target_rollback is not None else (state.get("rollback") or {})
    source_ref = _deployment_ref(current)
    rollback_ref = _deployment_ref(rollback)
    materials = restore_materials or {}
    binding = materials.get("compose_binding") or {}
    sha256 = str(result.get("sha256") or "")
    return {
        "schema": MANIFEST_SCHEMA_V2,
        "restore_set_id": _restore_set_id(sha256, source_ref["image_id"]),
        "policy_version": POLICY_VERSION,
        "backup_file": backup_file,
        "created_at": _iso(now),
        "verified_at": _iso(now),
        "bytes": int(result.get("bytes") or 0),
        "sha256": sha256,
        "integrity": str(result.get("integrity") or ""),
        "revision": str(result.get("revision") or ""),
        "files": int(result.get("files") or 0),
        "parts": int(result.get("parts") or 0),
        "jobs": int(result.get("jobs") or 0),
        "cleanups": int(result.get("cleanups") or 0),
        "source": source,
        "deployment_status": deployment_status,
        "deployed_at": None,
        "source_deployment": source_ref,
        "target_rollback": rollback_ref,
        "source_image_id": source_ref["image_id"],
        "source_image_ref": source_ref["image_ref"],
        "source_version": source_ref["version"],
        "rollback_image_id": rollback_ref["image_id"],
        "rollback_image_ref": rollback_ref["image_ref"],
        "rollback_compose_ref": rollback_ref["image_ref"],
        "compose_binding": binding,
        "image_availability": {
            "mode": "local_immutable_id",
            "image_id": source_ref["image_id"],
        },
        "restore_drill": {
            "status": "not_drilled",
            "at": None,
            "producer": "",
            "policy_version": POLICY_VERSION,
        },
        "secret_key_present": secret_present,
        "secret_key_mode": secret_mode,
        "migration_checkpoint": False,
        "pinned": False,
        "manual": False,
        "restore_copy_schema": "tgcopy-restore-copy-2",
        **{key: materials.get(key, "") for key in (
            "secret_copy_file",
            "secret_copy_bytes",
            "secret_copy_sha256",
            "compose_copy_file",
            "compose_copy_bytes",
            "compose_copy_sha256",
        )},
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
    compose: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    if not db.is_file():
        raise StorageError(f"database not found: {db}")
    now = now or _now()
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    destination = _unique_backup_path(backup_dir, f"tgcopy-{source}-{stamp}")
    result = backup_sqlite.backup(db, destination)
    if result.get("integrity") != "ok" or not result.get("revision"):
        raise StorageError("backup verification failed")
    current = state.get("current") or {}
    rollback = state.get("rollback") or current
    materials = _restore_materials(
        destination,
        data_dir,
        compose,
        service=policy.service,
        image_id=str(current.get("image_id") or ""),
    )
    manifest = _base_manifest(
        result,
        backup_file=destination.name,
        source=source,
        state=state,
        data_dir=data_dir,
        now=now,
        deployment_status=deployment_status,
        restore_materials=materials,
        source_deployment=current,
        target_rollback=rollback,
    )
    write_manifest(destination, manifest)
    return destination, manifest


def _verify_backup_database(backup_path: Path) -> tuple[bool, str, dict[str, Any]]:
    """Open a backup read-only and derive restorability evidence from its bytes.

    Manifest statements are claims, not proof. The database itself must pass
    SQLite integrity checks and expose a non-empty Alembic revision and the core
    library tables. Only read-only statements are executed.
    """
    details: dict[str, Any] = {"revision": None, "files": None, "parts": None, "jobs": None, "quick_check": False}
    try:
        uri = "file:" + backup_path.as_posix().replace("?", "%3f").replace("#", "%23") + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            conn.execute("PRAGMA query_only = ON")
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            if rows != [("ok",)]:
                return False, "sqlite_integrity", details
            qrows = conn.execute("PRAGMA quick_check").fetchall()
            if qrows != [("ok",)]:
                return False, "sqlite_quick_check", details
            details["quick_check"] = True
            rev_row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
            revision = str(rev_row[0]) if rev_row and rev_row[0] else ""
            if not revision:
                return False, "sqlite_revision_missing", details
            details["revision"] = revision
            for table, key in (("library_files", "files"), ("library_parts", "parts"), ("library_jobs", "jobs")):
                count = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
                details[key] = int(count[0]) if count else None
            if not details["files"]:
                return False, "sqlite_files_empty", details
            return True, "ok", details
        finally:
            conn.close()
    except sqlite3.Error:
        return False, "sqlite_invalid", details


def _verify_manifest(backup_path: Path, manifest: Any) -> tuple[bool, str]:
    if not isinstance(manifest, dict):
        return False, "manifest_not_object"
    schema = manifest.get("schema")
    if schema not in MANIFEST_SCHEMAS:
        return False, "manifest_schema"
    if manifest.get("backup_file") != backup_path.name:
        return False, "manifest_name_mismatch"
    if manifest.get("integrity") != "ok" or not manifest.get("revision"):
        return False, "manifest_integrity"
    if _parse_iso(manifest.get("created_at")) is None:
        return False, "manifest_created_at"
    if schema == MANIFEST_SCHEMA_V2:
        if not str(manifest.get("restore_set_id") or ""):
            return False, "manifest_restore_set_id"
        source = manifest.get("source_deployment")
        if not isinstance(source, dict) or not str(source.get("image_id") or "").startswith("sha256:"):
            return False, "manifest_source_deployment"
        binding = manifest.get("compose_binding")
        if not isinstance(binding, dict) or not str(binding.get("service") or ""):
            return False, "manifest_compose_binding"
        if manifest.get("compose_copy_file") and not binding.get("compose_sha256"):
            return False, "manifest_compose_binding"
        if not isinstance(manifest.get("restore_drill"), dict):
            return False, "manifest_restore_drill"
    try:
        st = os.lstat(backup_path)
    except FileNotFoundError:
        return False, "backup_missing"
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return False, "backup_not_regular"
    if int(manifest.get("bytes") or -1) != st.st_size:
        return False, "manifest_size_mismatch"
    if str(manifest.get("sha256") or "") != _sha256(backup_path):
        return False, "manifest_sha256_mismatch"
    ok, why, details = _verify_backup_database(backup_path)
    if not ok:
        return False, why
    if details["revision"] != manifest.get("revision"):
        return False, "manifest_revision_mismatch"
    for key in ("files", "parts", "jobs"):
        claimed = manifest.get(key)
        if claimed is not None and int(claimed) != details.get(key):
            return False, f"manifest_{key}_mismatch"
    for prefix in ("secret_copy", "compose_copy"):
        copy_name = manifest.get(f"{prefix}_file")
        if not copy_name:
            continue
        copy_path = backup_path.with_name(str(copy_name))
        try:
            st = os.lstat(copy_path)
        except FileNotFoundError:
            return False, f"{prefix}_missing"
        if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode) or st.st_uid != os.geteuid():
            return False, f"{prefix}_untrusted"
        if st.st_mode & 0o077 or st.st_nlink != 1:
            return False, f"{prefix}_untrusted"
        if int(manifest.get(f"{prefix}_bytes") or -1) != st.st_size:
            return False, f"{prefix}_size_mismatch"
        expected_sha = str(manifest.get(f"{prefix}_sha256") or "")
        if schema == MANIFEST_SCHEMA_V2 and not expected_sha:
            return False, f"{prefix}_sha256_missing"
        if expected_sha and _sha256(copy_path) != expected_sha:
            return False, f"{prefix}_sha256_mismatch"
    return True, "ok"


def scan_backups(
    backup_dir: Path,
    policy: Policy,
    *,
    verify_hash: bool = True,
    docker: Any = None,
    service: str | None = None,
) -> dict[str, Any]:
    """Inventory backup sets and classify their recoverability evidence.

    restore_complete is true only for a material-verified restore set: the
    database passes integrity checks, the restore secret pairs with the
    backup's encrypted rows, the restore compose pins the exact source image,
    and that image is locally present with matching OCI labels.
    """
    service = service or policy.service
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
        db_ok, db_why, db_details = _verify_backup_database(path)
        db_evidence = {
            "verified": db_ok,
            "reason": db_why,
            "revision": db_details.get("revision"),
            "files": db_details.get("files"),
            "parts": db_details.get("parts"),
            "jobs": db_details.get("jobs"),
        }
        manifest_status = ""
        material: dict[str, Any] = {"status": "db_verified", "evidence": {}}
        if manifest_present:
            manifest_status = str((manifest or {}).get("deployment_status") or "")
            if manifest is None:
                kind = "invalid"
                reasons.append("manifest_unreadable")
            else:
                ok, why = _verify_manifest(path, manifest) if verify_hash else (True, "unverified_hash")
                if not ok:
                    kind = "invalid"
                    reasons.append(why)
                elif not db_ok:
                    kind = "invalid"
                    reasons.append(db_why)
                else:
                    if manifest_status in ("deployed", "verified"):
                        kind = "verified"
                    elif manifest_status == "pending":
                        kind = "pending"
                        reasons.append("deployment_pending")
                    elif manifest_status == "failed":
                        kind = "failed"
                        reasons.append("deployment_failed")
                    else:
                        kind = "invalid"
                        reasons.append("manifest_status")
                    if kind == "verified":
                        if verify_hash:
                            material = _verify_materials(path, manifest, docker=docker, service=service)
                            if material["status"] == "failed":
                                kind = "invalid"
                                reasons.append("material_verification_failed")
                                reasons.extend(str(r) for r in material["evidence"].get("reasons", [])[:4])
                        else:
                            material = {"status": "db_verified", "evidence": {"reasons": ["hash_unverified"]}}
        elif APP_BACKUP_RE.match(name) and db_ok:
            kind = "verified"
            reasons.append("app_backup_db_verified")
        elif APP_BACKUP_RE.match(name):
            kind = "invalid"
            reasons.append(db_why)
        else:
            reasons.append("legacy_no_manifest")
        material_status = material.get("status") if kind == "verified" else "failed" if kind == "invalid" else "db_verified"
        material_evidence = material.get("evidence") or {}
        drill_evidence = material_evidence.get("drill") or {}
        record = {
            "name": name,
            "path": path,
            "bytes": st.st_size,
            "sha256": (manifest or {}).get("sha256", "") if manifest is not None else "",
            "created_at": (manifest or {}).get("created_at") or _iso(datetime.fromtimestamp(st.st_mtime, timezone.utc)),
            "kind": kind,
            "manifest": manifest,
            "manifest_present": manifest_present,
            "manifest_status": manifest_status,
            "restore_set_id": str((manifest or {}).get("restore_set_id") or ""),
            "material_status": material_status,
            "material_evidence": material_evidence,
            "restore_drill_verified": bool(drill_evidence.get("status") == "verified"),
            "restore_complete": bool(kind == "verified" and material_status == "material_verified"),
            "db_evidence": db_evidence,
            "source": "app" if APP_BACKUP_RE.match(name) else ("manifest" if manifest_present else "legacy"),
            "reasons": reasons,
            "manifest_path": str(manifest_file) if manifest_present else "",
            "mtime_ns": st.st_mtime_ns,
            "inode": st.st_ino,
            "dev": st.st_dev,
            "uid": st.st_uid,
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
    if current_revision and revision and revision == current_revision and verified and item["name"] == verified[0]["name"]:
        reasons.append("latest_verified")
    restorable = [v for v in verified if v.get("restore_complete")]
    if restorable and item["name"] == restorable[0]["name"]:
        reasons.append("latest_recoverable")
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
    # Independent barrier: never drop below the minimum number of material
    # restore sets (DB + paired secret + pinned compose + verified image).
    restorable = [item for item in verified if item.get("restore_complete")]
    allowed_remove = max(0, len(restorable) - policy.backup_min_restore_sets)
    kept_remove: list[dict[str, Any]] = []
    removed_complete = 0
    for item in remove:
        if item.get("restore_complete"):
            if removed_complete >= allowed_remove:
                protected[item["name"]] = sorted(
                    set(protected.get(item["name"], []) + ["minimum_restore_sets"])
                )
                continue
            removed_complete += 1
        kept_remove.append(item)
    remove = kept_remove
    return {
        "keep": [item["name"] for item in keep],
        "older": [item["name"] for item in older],
        "remove": remove,
        "protected": protected,
        "remove_bytes": sum(item["bytes"] for item in remove),
        "material_restore_sets": len(restorable),
    }


def _scan_staging(
    backup_dir: Path,
    runtime_dirs: list[Path],
    policy: Policy,
    now: datetime,
    *,
    extra_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    """Inventory every staging/temporary file; only old, verified ones are removable."""
    removable: list[dict[str, Any]] = []
    total_files = 0
    total_bytes = 0
    complete = True

    def consider(directory: Path, predicate: Any, max_age: int) -> None:
        nonlocal complete, total_files, total_bytes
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
                        total_files += 1
                        total_bytes += st.st_size
                        age = now.timestamp() - st.st_mtime
                        if age < max_age or st.st_uid != os.geteuid() or st.st_nlink != 1:
                            continue
                        removable.append(
                            {
                                "dir": str(directory),
                                "name": entry.name,
                                "bytes": st.st_size,
                                "inode": st.st_ino,
                                "mtime_ns": st.st_mtime_ns,
                                "dev": st.st_dev,
                                "uid": st.st_uid,
                            }
                        )
                    except OSError:
                        complete = False
        except OSError:
            complete = False

    consider(
        backup_dir,
        lambda name: name.endswith(".tmp"),
        policy.temp_backup_max_age_seconds,
    )
    for runtime_dir in runtime_dirs:
        for sub in ("staging", "tmp"):
            consider(runtime_dir / sub, lambda name: True, policy.staging_max_age_seconds)
    for directory in extra_dirs or []:
        consider(directory, lambda name: True, policy.staging_max_age_seconds)
    return {
        "files": removable,
        "bytes": total_bytes,
        "files_total": total_files,
        "removable_bytes": sum(item["bytes"] for item in removable),
        "complete": complete,
    }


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
        if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
            raise StorageError(f"refusing to unlink non-regular file: {name}")
        if st.st_nlink != 1:
            raise StorageError(f"refusing to unlink hardlinked file: {name}")
        if expected is not None:
            if expected.get("inode") and int(expected["inode"]) != st.st_ino:
                raise StorageError(f"inode changed before delete: {name}")
            if expected.get("mtime_ns") and int(expected["mtime_ns"]) != st.st_mtime_ns:
                raise StorageError(f"mtime changed before delete: {name}")
            if expected.get("bytes") is not None and int(expected["bytes"]) != st.st_size:
                raise StorageError(f"size changed before delete: {name}")
            if expected.get("dev") is not None and int(expected["dev"]) != st.st_dev:
                raise StorageError(f"device changed before delete: {name}")
            if expected.get("uid") is not None and int(expected["uid"]) != st.st_uid:
                raise StorageError(f"owner changed before delete: {name}")
        os.unlink(name, dir_fd=dir_fd)
        return True
    finally:
        os.close(dir_fd)


def _read_state(path: Path) -> dict[str, Any]:
    if not os.path.lexists(path):
        return {}
    _check_private_dir(path.parent)
    _check_trusted_file(path, max_bytes=256 * 1024)
    try:
        raw = _read_json_file(path, max_bytes=256 * 1024)
    except (StorageError, OSError, ValueError, json.JSONDecodeError) as exc:
        raise StorageError(f"deployment state is unreadable: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("schema") != STATE_SCHEMA:
        raise StorageError("deployment state schema is invalid")
    return raw


def _write_state(path: Path, state: dict[str, Any]) -> None:
    _check_private_dir(path.parent)
    _atomic_write_json(path, state, mode=0o600)


class LockUnavailable(RuntimeError):
    pass


def acquire_state_lock(state_dir: Path, *, create: bool, gid: int | None = None) -> int:
    """Single operator lock shared by deploy and every backup producer.

    The lock lives in a root-owned directory that the app cannot write, so an
    app-side process cannot forge lock presence or replace the lock file.
    """
    state_dir = Path(state_dir)
    if create:
        _ensure_state_dir(state_dir, gid=gid)
    else:
        _check_private_dir(state_dir)
    lock_path = state_dir / LOCK_NAME
    fd = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o640,
    )
    try:
        # The app shares this lock read-only (flock works on a read-only fd), so
        # the file is group-readable but never group/world-writable.  The group
        # is the app's data group, set once when the state dir is created.
        if gid is not None:
            os.fchown(fd, -1, gid)
            os.fchmod(fd, 0o640)
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.geteuid()
            or st.st_mode & 0o027
            or st.st_nlink != 1
        ):
            raise StorageError("lock file ownership/mode is untrusted")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockUnavailable("another deployment or maintenance holds the lock") from exc
        return fd
    except BaseException:
        os.close(fd)
        raise


def release_state_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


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
    compose: Path | None = None,
    service: str = "tg-copy",
) -> tuple[Path, Path]:
    """Write the pending manifest for a pre-deploy backup.

    The restore compose is pinned to the PREVIOUS immutable image ID: the
    operator may already have replaced the compose file with the candidate, so
    the copy must describe the deployment the backup actually came from.
    """
    now = now or _now()
    destination = Path(str(result["destination"]))
    if destination.parent.resolve() != backup_dir.resolve():
        raise StorageError("backup destination outside backup_dir")
    previous = previous or {}
    image_id = str(previous.get("image_id") or "")
    if not image_id:
        raise StorageError("previous deployment image id required for deploy backup")
    previous_ref = {
        "image_id": image_id,
        "image_ref": str(previous.get("image_ref") or ""),
        "version": str(previous.get("version") or ""),
        "revision": str(previous.get("revision") or ""),
        "title": str(previous.get("title") or service),
    }
    state = {"current": previous_ref, "rollback": previous_ref}
    materials = _restore_materials(destination, data_dir, compose, service=service, image_id=image_id)
    manifest = _base_manifest(
        result,
        backup_file=destination.name,
        source="deploy",
        state=state,
        data_dir=data_dir,
        now=now,
        deployment_status="pending",
        restore_materials=materials,
        source_deployment=previous_ref,
        target_rollback=previous_ref,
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
    if not isinstance(manifest, dict) or manifest.get("schema") not in MANIFEST_SCHEMAS:
        raise StorageError("manifest invalid while finalizing")
    manifest["deployment_status"] = status
    manifest["deployed_at"] = _iso(_now()) if status == "deployed" else None
    if new_image:
        manifest["new_image_id"] = str(new_image.get("id") or "")
        manifest["new_image_ref"] = str(new_image.get("ref") or "")
        manifest["new_version"] = str(new_image.get("version") or "")
        manifest["new_revision"] = str(new_image.get("revision") or new_revision or "")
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


CACHE_STATUS_SCHEMA = "tgcopy-cache-governance-1"
CACHE_STATUS_NAME = "library-cache-status.json"
CACHE_MODES = ("off", "report_only", "enforce")
CACHE_STALE_SECONDS = 900


def _int_field(raw: dict[str, Any], key: str, default: int | None = None) -> int | None:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return default
    return value


def _read_cache_governance(data_dir: Path, now: datetime) -> dict[str, Any] | None:
    path = data_dir / "runtime" / CACHE_STATUS_NAME
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 256 * 1024:
            return None
        raw = _read_json_file(path, max_bytes=256 * 1024)
    except (OSError, StorageError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != CACHE_STATUS_SCHEMA:
        return None
    mode = raw.get("mode") if raw.get("mode") in CACHE_MODES else "unknown"
    generated = raw.get("generated_at")
    generated_dt = _parse_iso(generated)
    age = int((now - generated_dt).total_seconds()) if generated_dt else None
    reasons_raw = raw.get("bypass_reasons")
    reasons: dict[str, int] = {}
    if isinstance(reasons_raw, dict):
        for key, value in list(reasons_raw.items())[:16]:
            if isinstance(key, str) and isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                reasons[key[:40]] = value
    return {
        "available": True,
        "generated_at": _iso(generated_dt) if generated_dt else None,
        "age_seconds": age,
        "stale": age is None or age > CACHE_STALE_SECONDS,
        "mode": mode,
        "high_watermark_bytes": _int_field(raw, "high_watermark_bytes"),
        "low_watermark_bytes": _int_field(raw, "low_watermark_bytes"),
        "bytes": _int_field(raw, "bytes"),
        "chunks": _int_field(raw, "chunks"),
        "temp_bytes": _int_field(raw, "temp_bytes"),
        "active_leases": _int_field(raw, "active_leases"),
        "pinned_bytes": _int_field(raw, "pinned_bytes"),
        "ttl_seconds": _int_field(raw, "ttl_seconds"),
        "expired_chunks": _int_field(raw, "expired_chunks"),
        "evictions": _int_field(raw, "evictions"),
        "evictions_bytes": _int_field(raw, "evictions_bytes"),
        "bypasses": _int_field(raw, "bypasses"),
        "bypass_reasons": reasons,
        "last_action": str(raw.get("last_action") or "none")[:40],
        "last_action_at": str(raw.get("last_action_at") or "")[:40] or None,
        "last_action_bytes": _int_field(raw, "last_action_bytes"),
        "skip_reason": str(raw.get("skip_reason") or "")[:80],
    }


def _cache_action(status: dict[str, Any] | None, cache_bytes: int, policy: Policy) -> str:
    if status is None:
        return "unknown"
    mode = status.get("mode")
    if mode == "off":
        return "off"
    if status.get("skip_reason") in ("all_pinned", "pinned_unknown"):
        return "protected"
    high = status.get("high_watermark_bytes") or policy.cache_soft_bytes
    if cache_bytes > high:
        return "evict" if mode == "enforce" else "report_only"
    return "none"


def _restore_set_facts(
    backups: dict[str, Any], external: dict[str, Any] | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[str]]:
    external = external or {}
    all_verified = list(backups.get("verified") or []) + list(external.get("verified") or [])
    restore_sets = [item for item in all_verified if item.get("restore_complete")]
    restore_sets.sort(key=lambda item: (str(item.get("created_at")), item["name"]), reverse=True)
    images: set[str] = set()
    for item in restore_sets:
        manifest = item.get("manifest") or {}
        for ref in (manifest.get("source_deployment") or {}, manifest.get("target_rollback") or {}):
            image_id = str(ref.get("image_id") or "")
            if image_id:
                images.add(image_id)
    return all_verified, restore_sets, images


def _inventory_summary(
    *,
    compose_dir: Path,
    backup_dir: Path,
    data_dir: Path,
    backups: dict[str, Any],
    external: dict[str, Any] | None,
    policy: Policy,
    now: datetime,
) -> dict[str, Any] | None:
    roots = [{"id": "managed", "path": backup_dir, "role": "managed"}]
    app_dir = data_dir / "backups"
    if app_dir.resolve() != backup_dir.resolve():
        roots.append({"id": "app", "path": app_dir, "role": "app"})
    roots.append({"id": "logs", "path": data_dir / "logs", "role": "logs"})
    old_root = compose_dir / "backups"
    if old_root.is_dir() and old_root.resolve() != backup_dir.resolve():
        roots.append({"id": "old", "path": old_root, "role": "legacy"})
    sets_by_name = {item["name"]: item for item in backups.get("sets") or []}
    for item in (external or {}).get("sets") or []:
        sets_by_name.setdefault(item["name"], item)
    managed_verified = backups.get("verified") or []
    external_verified = (external or {}).get("verified") or []
    protected_names = {
        item["name"]
        for item in managed_verified + external_verified
        if item.get("restore_complete")
    }
    retained_names = {
        item["name"]
        for item in managed_verified[: policy.backup_keep] + external_verified[: policy.backup_keep]
    }
    try:
        inv = storage_ledger.inventory_backups(
            roots=roots,
            now=now,
            sets_by_name=sets_by_name,
            protected_names=protected_names,
            retained_names=retained_names,
        )
    except Exception:
        return None
    return {
        "complete": bool(inv.get("complete")),
        "summary": inv.get("summary") or {},
        "read_only": True,
    }


def _collect(
    *,
    docker: Any,
    compose: Path,
    service: str,
    db: Path,
    backup_dir: Path,
    data_dir: Path,
    state_dir: Path,
    policy: Policy,
    now: datetime,
    verify_hash: bool,
) -> dict[str, Any]:
    runtime_dir = data_dir / "runtime"
    cache_dir = data_dir / "cache" / "library"
    inv = inspect_docker(docker, compose, service)
    state_path = state_dir / "storage-state.json"
    state = _read_state(state_path)
    backups = scan_backups(backup_dir, policy, verify_hash=verify_hash, docker=docker, service=service)
    app_backup_dir = data_dir / "backups"
    external = None
    if app_backup_dir.resolve() != backup_dir.resolve() and app_backup_dir.exists():
        try:
            external = scan_backups(
                app_backup_dir, policy, verify_hash=verify_hash, docker=docker, service=service
            )
        except Exception:
            external = {
                "sets": [], "verified": [], "legacy_sets": 0, "legacy_bytes": 0,
                "managed_bytes": 0, "total_bytes": 0, "scan_complete": False,
            }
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
    staging = _scan_staging(backup_dir, [runtime_dir, state_dir], policy, now)
    audit_path = state_dir / "storage-audit.json"
    audit_bytes = 0
    try:
        st = os.lstat(audit_path)
        if stat.S_ISREG(st.st_mode):
            audit_bytes = st.st_size
    except OSError:
        pass
    compose_dir = Path(compose).parent
    ledger: dict[str, Any] | None = None
    try:
        ledger = storage_ledger.collect_ledger(
            state_dir=state_dir,
            data_dir=data_dir,
            backup_dir=backup_dir,
            compose_dir=compose_dir,
            now=now,
            budget_bytes=policy.managed_overhead_soft_bytes,
        )
    except Exception:
        ledger = None
    inventory = _inventory_summary(
        compose_dir=compose_dir,
        backup_dir=backup_dir,
        data_dir=data_dir,
        backups=backups,
        external=external,
        policy=policy,
        now=now,
    )
    cache_status = _read_cache_governance(data_dir, now)
    cache_action = _cache_action(cache_status, cache_bytes, policy)
    return {
        "now": now,
        "runtime_dir": runtime_dir,
        "state_dir": state_dir,
        "state_path": state_path,
        "audit_path": audit_path,
        "cache_dir": cache_dir,
        "cache_bytes": cache_bytes,
        "cache_complete": cache_complete,
        "cache_safe": cache_safe,
        "cache_status": cache_status,
        "cache_action": cache_action,
        "inv": inv,
        "state": state,
        "backups": backups,
        "external_backups": external,
        "ledger": ledger,
        "inventory": inventory,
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
    backups = ctx["backups"]
    external = ctx.get("external_backups") or {}
    all_verified, restore_sets, restore_images = _restore_set_facts(backups, external)
    image_plan = classify_images(inv, ctx["state"], policy, restore_source_images=restore_images)
    complete_count = len(restore_sets)
    need_restore = max(0, policy.backup_min_restore_sets - complete_count)
    newest_restore = max((item.get("created_at") or "" for item in restore_sets), default="")
    newest_dt = _parse_iso(newest_restore) if newest_restore else None
    fresh_due = newest_dt is None or (ctx["now"] - newest_dt).total_seconds() >= 20 * 3600
    if need_restore == 0 and fresh_due:
        # RPO: create one fresh material-verified set per day even when full.
        need_restore = 1
    backup_plan = plan_backup_removals(
        backups, state=ctx["state"], policy=policy, current_revision=ctx["revision"]
    )
    deletion_blocked: list[str] = []
    if not backups.get("scan_complete") or not external.get("scan_complete", True):
        deletion_blocked.append("backup_scan_incomplete")
    if complete_count < policy.backup_min_restore_sets:
        deletion_blocked.append("restore_sets_below_minimum")
    if fresh_due:
        # RPO is about to be refreshed by a new backup: until that set exists
        # and re-verifies, no destructive category may open.
        deletion_blocked.append("restore_rpo_exceeded")
    if not image_plan.get("delete_allowed"):
        deletion_blocked.append("image_ledger_issues")
    if deletion_blocked:
        image_plan = {**image_plan, "remove": [], "delete_allowed": False}
        backup_plan = {**backup_plan, "remove": [], "remove_bytes": 0}
    return {
        "images": image_plan,
        "backups": backup_plan,
        "create_restore_sets": need_restore,
        "staging_files": ctx["staging"]["files"],
        "cache": {
            "bytes": ctx["cache_bytes"],
            "budget_bytes": policy.cache_soft_bytes,
            "action": ctx.get("cache_action") or "unknown",
        },
        "restore_sets": complete_count,
        "restore_drill_verified": sum(1 for item in all_verified if item.get("restore_drill_verified")),
        "material_unverified_sets": len(all_verified) - complete_count,
        "deletion_blocked": deletion_blocked,
    }


def _execute_plan(
    *,
    ctx: dict[str, Any],
    plan: dict[str, Any],
    policy: Policy,
    docker: Any,
    compose: Path,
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
        "reclaimed_file_bytes": 0,
        "reclaimed_image_bytes_estimate": 0,
        "reclaimed_bytes_estimate": 0,
        "errors": [],
        "refused_images": [],
        "skipped_categories": [],
    }

    def fail(message: str) -> None:
        summary["errors"].append(message)

    def fresh_state() -> dict[str, Any]:
        state = _read_state(ctx["state_path"])
        return state

    def fresh_scan() -> tuple[dict[str, Any], dict[str, Any]]:
        backups = scan_backups(
            backup_dir, policy, verify_hash=True, docker=docker, service=policy.service
        )
        app_dir = data_dir / "backups"
        if app_dir.is_dir() and app_dir.resolve() != backup_dir.resolve():
            external = scan_backups(
                app_dir, policy, verify_hash=True, docker=docker, service=policy.service
            )
        else:
            external = {
                "sets": [], "verified": [], "legacy_sets": 0, "legacy_bytes": 0,
                "managed_bytes": 0, "total_bytes": 0, "scan_complete": True,
            }
        return backups, external

    def gate_ok(backups: dict[str, Any], external: dict[str, Any]) -> bool:
        all_verified, restore_sets, _images = _restore_set_facts(backups, external)
        if not backups.get("scan_complete") or not external.get("scan_complete", True):
            fail("backup_scan_incomplete")
            return False
        if len(restore_sets) < policy.backup_min_restore_sets:
            fail(f"restore_sets_below_minimum: {len(restore_sets)}")
            return False
        newest = max((str(item.get("created_at") or "") for item in restore_sets), default="")
        newest_dt = _parse_iso(newest) if newest else None
        if newest_dt is None or (now - newest_dt).total_seconds() > 26 * 3600:
            fail("restore_rpo_exceeded")
            return False
        return True

    def close_destructive(reason: str) -> None:
        for category in ("backup_removal", "image_removal", "staging_cleanup"):
            if category not in summary["skipped_categories"]:
                summary["skipped_categories"].append(category)
        summary["closed_reason"] = reason

    # 1) Create first. A failure here closes the gate for every destructive
    # category: an incomplete restore inventory never licenses a deletion.
    state = fresh_state()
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
                compose=compose,
            )
            summary["created_backup_sets"] += 1
        except Exception as exc:
            create_failed = True
            fail(f"backup_create_failed: {str(exc)[:160]}")
            break
    if create_failed:
        summary["backup_create_failed"] = True
        close_destructive("backup_create_failed")
        return summary

    # 2) Re-establish the strong barrier from actual materials after creation.
    backups, external = fresh_scan()
    if not gate_ok(backups, external):
        close_destructive("restore_gate_failed")
        return summary

    # 3) Backup removal. Re-scan (hash + material verification) for every
    # candidate; never trust an earlier plan or verify_hash=False.
    state = fresh_state()
    while True:
        backups, external = fresh_scan()
        if not gate_ok(backups, external):
            close_destructive("restore_gate_failed")
            break
        removal_plan = plan_backup_removals(
            backups, state=state, policy=policy, current_revision=ctx["revision"]
        )
        candidates = removal_plan["remove"]
        if not candidates:
            break
        item = candidates[0]
        try:
            manifest_path = _manifest_path(item["path"])
            manifest = _read_json_file(manifest_path, max_bytes=256 * 1024)
            ok, why = _verify_manifest(item["path"], manifest)
            if not ok:
                fail(f"backup_reverify_failed: {item['name']}: {why}")
                break
            expected = {
                "inode": item["inode"], "mtime_ns": item["mtime_ns"],
                "bytes": item["bytes"], "dev": item.get("dev"), "uid": item.get("uid"),
            }
            before = _safe_dir(backup_dir)
            if not before or not _safe_unlink_dir(backup_dir, item["name"], expected):
                fail(f"backup_unlink_refused: {item['name']}")
                break
            summary["removed_backup_sets"] += 1
            summary["reclaimed_file_bytes"] += item["bytes"]
            sidecars = [manifest_path.name, item["name"] + "-wal", item["name"] + "-shm"]
            sidecars += [
                str(manifest.get(k)) for k in ("secret_copy_file", "compose_copy_file") if manifest.get(k)
            ]
            for side in sidecars:
                try:
                    if os.path.lexists(backup_dir / side) and not _safe_unlink_dir(backup_dir, side):
                        fail(f"backup_sidecar_refused: {side}")
                except Exception as exc:
                    fail(f"backup_sidecar_failed: {side}: {str(exc)[:120]}")
        except Exception as exc:
            fail(f"backup_remove_failed: {item['name']}: {str(exc)[:160]}")
            break
        if any(e.startswith(("backup_reverify", "backup_sidecar", "backup_unlink")) for e in summary["errors"]):
            break
        if summary["removed_backup_sets"] > 256:
            fail("backup_remove_bounded")
            break

    # 4) Images: re-inventory WITH compose, protect every image referenced by a
    # material-verified restore set, then remove exact image IDs only when the
    # unified fail-closed gate still allows it.
    if not summary["errors"]:
        state = fresh_state()
        for _ in range(64):
            try:
                fresh_inv = inspect_docker(docker, compose, policy.service)
                if not fresh_inv.available:
                    fail(f"image_inventory_failed: {str(fresh_inv.error)[:120]}")
                    break
                backups, external = fresh_scan()
                _all, _restore_sets, restore_images = _restore_set_facts(backups, external)
                fresh_plan = classify_images(
                    fresh_inv, state, policy, restore_source_images=restore_images
                )
                if not fresh_plan.get("delete_allowed"):
                    break
                candidates = list(fresh_plan["remove"])
                if not candidates:
                    break
                image_id = candidates[0]
                info = fresh_inv.images.get(image_id)
                if info is None:
                    break
                if not all(tag.startswith(f"{policy.service}:") for tag in info.tags) or not _image_identity_valid(
                    info, policy.service
                ):
                    break
                rc, _stdout, stderr = docker.run_result(["image", "rm", image_id])
                if rc == 0:
                    summary["removed_images"] += 1
                    summary["reclaimed_image_bytes_estimate"] += info.unique_bytes
                    summary["reclaimed_bytes_estimate"] += info.unique_bytes
                else:
                    summary["refused_images"].append(image_id[:19])
                    fail(f"image_remove_refused: {image_id[:19]}: {stderr.strip()[:120]}")
                    break
            except Exception as exc:
                fail(f"image_remove_failed: {str(exc)[:120]}")
                break
    else:
        if "image_removal" not in summary["skipped_categories"]:
            summary["skipped_categories"].append("image_removal")

    # 5) Staging cleanup only when the earlier categories completed cleanly.
    if not summary["errors"]:
        for item in ctx["staging"]["files"]:
            try:
                directory = Path(item["dir"])
                if not _safe_dir(directory):
                    fail(f"temp_unsafe_dir: {item['dir']}")
                    continue
                expected = {
                    "inode": item["inode"], "mtime_ns": item["mtime_ns"],
                    "bytes": item["bytes"], "dev": item.get("dev"), "uid": item.get("uid"),
                }
                if _safe_unlink_dir(directory, item["name"], expected):
                    summary["removed_temp_files"] += 1
                    summary["reclaimed_file_bytes"] += item["bytes"]
                else:
                    fail(f"temp_unlink_refused: {item['name']}")
            except Exception as exc:
                fail(f"temp_remove_failed: {item['name']}: {str(exc)[:120]}")
    else:
        if "staging_cleanup" not in summary["skipped_categories"]:
            summary["skipped_categories"].append("staging_cleanup")

    summary["reclaimed_bytes_estimate"] += summary["reclaimed_file_bytes"]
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
    external = ctx.get("external_backups") or {
        "sets": [], "verified": [], "legacy_sets": 0, "legacy_bytes": 0,
        "managed_bytes": 0, "total_bytes": 0, "scan_complete": True,
    }
    fs = ctx["fs"]
    thresholds = ctx["thresholds"]
    state = ctx["state"]
    all_verified, restore_sets, restore_images = _restore_set_facts(backups, external)
    image_plan = classify_images(inv, state, policy, restore_source_images=restore_images)
    tgcopy_ids = image_plan["tgcopy_ids"]
    protected = image_plan["protected"]
    unknown_identity = sum(1 for i in tgcopy_ids if "unknown_identity" in protected.get(i, []))
    unique_bytes = sum(inv.images[i].unique_bytes for i in tgcopy_ids)
    virtual_bytes = sum(inv.images[i].size_bytes for i in tgcopy_ids)
    logs_total = ctx["container_log_bytes"] + ctx["app_logs_bytes"]
    all_backup_bytes = backups["total_bytes"] + external["total_bytes"]
    managed_total = (
        unique_bytes
        + all_backup_bytes
        + ctx["cache_bytes"]
        + logs_total
        + ctx["staging"]["bytes"]
        + ctx["audit_bytes"]
    )
    ledger = ctx.get("ledger")
    known_total = int(ledger["known_total_bytes"]) if ledger else managed_total
    verified = backups["verified"]
    ext_verified = external["verified"]
    complete_sets = len(restore_sets)
    managed_complete = sum(1 for item in verified if item.get("restore_complete"))
    ext_complete = sum(1 for item in ext_verified if item.get("restore_complete"))
    drill_verified = sum(1 for item in all_verified if item.get("restore_drill_verified"))
    material_unverified = len(all_verified) - complete_sets
    latest = restore_sets[0] if restore_sets else None
    latest_manifest = (latest.get("manifest") or {}) if latest else {}
    latest_at = str(latest.get("created_at")) if latest else None
    latest_dt = _parse_iso(latest_at) if latest_at else None
    rpo_age = int((ctx["now"] - latest_dt).total_seconds()) if latest_dt else None
    rpo_exceeded = rpo_age is None or rpo_age > 26 * 3600
    deployment_sets = sum(
        1 for item in all_verified
        if (item.get("manifest") or {}).get("deployment_status") == "deployed"
    )
    pending_sets = sum(1 for item in (backups["sets"] + external["sets"]) if item["kind"] == "pending")
    failed_sets = sum(1 for item in (backups["sets"] + external["sets"]) if item["kind"] == "failed")
    invalid_sets = sum(1 for item in (backups["sets"] + external["sets"]) if item["kind"] == "invalid")
    legacy_sets = backups["legacy_sets"] + external["legacy_sets"]
    legacy_bytes = backups["legacy_bytes"] + external["legacy_bytes"]
    managed_backup_bytes = backups["managed_bytes"] + external["managed_bytes"]
    protected_sets = [
        {
            "name": item["name"],
            "bytes": item["bytes"],
            "complete": bool(item.get("restore_complete")),
            "material_status": item.get("material_status") or "db_verified",
            "source": item.get("source", "manifest"),
            "reasons": _backup_protection_reasons(
                item, verified=verified, state=state, policy=policy, current_revision=ctx["revision"]
            ),
        }
        for item in verified
        if _backup_protection_reasons(
            item, verified=verified, state=state, policy=policy, current_revision=ctx["revision"]
        )
    ]

    blocked: list[str] = list(blocked_extra)
    warnings: list[str] = list(warnings_extra)
    partial: list[str] = []
    if fs["free_bytes"] < thresholds["host_free_hard_bytes"]:
        blocked.append("host_free_below_hard")
    elif fs["free_bytes"] < thresholds["host_free_warn_bytes"]:
        warnings.append("host_free_below_warn")
    if ledger is None:
        partial.append("ledger_unavailable")
        if managed_total > policy.managed_overhead_soft_bytes:
            warnings.append("managed_overhead_over_budget")
    elif known_total > policy.managed_overhead_soft_bytes:
        warnings.append("managed_overhead_over_budget")
    if ledger is not None and int(ledger.get("unknown_bytes") or 0) > 0:
        warnings.append("unknown_usage_present")
    if managed_backup_bytes > policy.backup_soft_bytes:
        warnings.append("backup_budget_over_budget")
    if ctx["cache_safe"] and ctx["cache_bytes"] > policy.cache_soft_bytes:
        warnings.append("cache_over_budget")
    if not ctx["cache_safe"] or not ctx["cache_complete"]:
        partial.append("cache_invalid")
    cache_status = ctx.get("cache_status")
    if cache_status is None:
        warnings.append("cache_governance_unknown")
    elif cache_status.get("stale"):
        warnings.append("cache_governance_stale")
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
    if not external.get("scan_complete", True):
        partial.append("app_backup_scan_incomplete")
    if not ctx["app_logs_complete"]:
        partial.append("app_logs_incomplete")
    if complete_sets < policy.backup_min_restore_sets:
        warnings.append("backup_sets_below_minimum")
    if material_unverified > 0:
        warnings.append("restore_material_unverified")
    if rpo_exceeded:
        warnings.append("restore_rpo_exceeded")
    if partial:
        warnings.append("incomplete_inventory")
    if inv.available and len(tgcopy_ids) > policy.images_keep:
        warnings.append("images_over_target")
    if ctx["secret"][0] and ctx["secret"][1] not in ("0600", "0400"):
        warnings.append("secret_key_mode_weak")
    if not ctx["secret"][0]:
        warnings.append("secret_key_missing")
    for issue in image_plan.get("ledger_issues") or []:
        warnings.append(issue)
    reasons = list(dict.fromkeys(blocked + warnings))
    status = "blocked" if blocked else "warn" if warnings else "normal"

    ledger_out: dict[str, Any] | None = None
    if ledger is not None:
        groups = {}
        for name, group in (ledger.get("groups") or {}).items():
            groups[name] = {
                "logical_bytes": int(group.get("logical_bytes") or 0),
                "allocated_bytes": int(group.get("allocated_bytes") or 0),
                "files": int(group.get("files") or 0),
                "complete": bool(group.get("complete")),
                "items": [
                    {
                        "id": str(item.get("id") or "")[:80],
                        "label": str(item.get("label") or "")[:80],
                        "state": str(item.get("state") or "")[:20],
                        "logical_bytes": int(item.get("logical_bytes") or 0),
                        "allocated_bytes": int(item.get("allocated_bytes") or 0),
                        "files": int(item.get("files") or 0),
                        "complete": bool(item.get("complete")),
                    }
                    for item in (group.get("items") or [])[:40]
                ],
            }
        ledger_out = {
            "schema": str(ledger.get("schema") or ""),
            "generated_at": ledger.get("generated_at"),
            "budget_bytes": int(ledger.get("budget_bytes") or policy.managed_overhead_soft_bytes),
            "known_total_bytes": known_total,
            "over_budget": bool(known_total > policy.managed_overhead_soft_bytes),
            "managed_bytes": int(ledger.get("managed_bytes") or 0),
            "managed_allocated_bytes": int(ledger.get("managed_allocated_bytes") or 0),
            "protected_legacy_bytes": int(ledger.get("protected_legacy_bytes") or 0),
            "protected_legacy_allocated_bytes": int(ledger.get("protected_legacy_allocated_bytes") or 0),
            "unknown_bytes": int(ledger.get("unknown_bytes") or 0),
            "complete": bool(ledger.get("complete")),
            "reclaimable_bytes": None,
            "groups": groups,
            "business_media": {"measured": False},
        }

    inventory = ctx.get("inventory")
    inventory_summary = None
    if inventory:
        inventory_summary = {
            "complete": bool(inventory.get("complete")),
            "summary": inventory.get("summary") or {},
            "read_only": True,
        }

    cache_out = {
        "bytes": ctx["cache_bytes"],
        "budget_bytes": policy.cache_soft_bytes,
        "managed_by_app": True,
        "mode": (cache_status or {}).get("mode") or "unknown",
        "action": ctx.get("cache_action") or "unknown",
        "governance_available": cache_status is not None,
        "generated_at": (cache_status or {}).get("generated_at"),
        "stale": bool((cache_status or {}).get("stale", True)),
        "high_watermark_bytes": (cache_status or {}).get("high_watermark_bytes") or policy.cache_soft_bytes,
        "low_watermark_bytes": (cache_status or {}).get("low_watermark_bytes") or int(policy.cache_soft_bytes * 4 // 5),
        "active_leases": (cache_status or {}).get("active_leases"),
        "pinned_bytes": (cache_status or {}).get("pinned_bytes"),
        "temp_bytes": (cache_status or {}).get("temp_bytes"),
        "chunks": (cache_status or {}).get("chunks"),
        "ttl_seconds": (cache_status or {}).get("ttl_seconds"),
        "expired_chunks": (cache_status or {}).get("expired_chunks"),
        "evictions": (cache_status or {}).get("evictions"),
        "evictions_bytes": (cache_status or {}).get("evictions_bytes"),
        "bypasses": (cache_status or {}).get("bypasses"),
        "bypass_reasons": (cache_status or {}).get("bypass_reasons") or {},
        "last_action": (cache_status or {}).get("last_action"),
        "last_action_at": (cache_status or {}).get("last_action_at"),
        "last_action_bytes": (cache_status or {}).get("last_action_bytes"),
        "skip_reason": (cache_status or {}).get("skip_reason") or "",
    }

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
            "known_total_bytes": known_total,
            "budget_bytes": policy.managed_overhead_soft_bytes,
            "ledger": ledger_out,
            "images": {
                "available": inv.available,
                "count": len(tgcopy_ids) if inv.available else None,
                "target": policy.images_keep,
                "unique_bytes": unique_bytes if inv.available else None,
                "virtual_bytes": virtual_bytes if inv.available else None,
                "protected_count": len([i for i in tgcopy_ids if i in protected]),
                "unknown_identity_count": unknown_identity,
                "containers": len(inv.containers) if inv.available else None,
                "restore_source_protected": len(restore_images),
            },
            "backups": {
                "verified_sets": len(all_verified),
                "db_verified_sets": len(all_verified),
                "complete_restore_sets": complete_sets,
                "material_verified_sets": complete_sets,
                "material_unverified_sets": material_unverified,
                "restore_drill_verified_sets": drill_verified,
                "restore_sets_target": policy.backup_keep,
                "latest_recoverable_at": latest_at,
                "latest_recoverable_version": str(latest_manifest.get("source_version") or "") or None,
                "latest_recoverable_image_id": str(latest_manifest.get("source_image_id") or "") or None,
                "latest_recoverable_set_id": str(latest_manifest.get("restore_set_id") or "") or None,
                "rpo_age_seconds": rpo_age,
                "rpo_exceeded": rpo_exceeded,
                "deployment_sets": deployment_sets,
                "pending_sets": pending_sets,
                "failed_sets": failed_sets,
                "invalid_sets": invalid_sets,
                "legacy_sets": legacy_sets,
                "legacy_bytes": legacy_bytes,
                "managed_bytes": managed_backup_bytes,
                "total_bytes": all_backup_bytes,
                "budget_bytes": policy.backup_soft_bytes,
                "keep": policy.backup_keep,
                "min_restore_sets": policy.backup_min_restore_sets,
                "external": {
                    "verified_sets": len(ext_verified),
                    "complete_restore_sets": ext_complete,
                    "legacy_sets": external["legacy_sets"],
                    "legacy_bytes": external["legacy_bytes"],
                    "total_bytes": external["total_bytes"],
                    "scan_complete": bool(external.get("scan_complete", True)),
                    "latest_verified_at": str(ext_verified[0].get("created_at")) if ext_verified else None,
                },
                "managed_dir": {
                    "verified_sets": len(verified),
                    "complete_restore_sets": managed_complete,
                    "total_bytes": backups["total_bytes"],
                },
                "protected": protected_sets[:50],
                "protected_count": len(protected_sets),
            },
            "cache": cache_out,
            "logs": {
                "container_bytes": ctx["container_log_bytes"],
                "app_bytes": ctx["app_logs_bytes"],
                "total_bytes": logs_total,
                "driver": log_info["driver"],
                "max_size": log_info["max_size"],
                "max_file": str(log_info["max_file"]) if log_info["max_file"] is not None else None,
                "compliant": log_info["compliant"],
            },
            "staging": {
                "bytes": ctx["staging"]["bytes"],
                "files": ctx["staging"].get("files_total", len(ctx["staging"]["files"])),
                "removable_bytes": ctx["staging"].get("removable_bytes", 0),
                "removable_files": len(ctx["staging"]["files"]),
            },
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
            "legacy_backup_sets": legacy_sets,
            "legacy_backup_bytes": legacy_bytes,
            "reason": "legacy_backups_without_manifest",
            "inventory": inventory_summary,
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
    action_id: str,
    outcome: str,
    fs_free_delta_bytes: int | None = None,
) -> dict[str, Any]:
    summary = summary or {}
    return {
        "at": _iso(now),
        "action_id": action_id,
        "mode": mode,
        "applied": apply,
        "outcome": outcome,
        "status": status["status"],
        "complete": status["complete"],
        "reasons": status["reasons"][:10],
        "partial_reasons": status["partial_reasons"][:10],
        "reclaimed_bytes": int(summary.get("reclaimed_file_bytes") or 0)
        + int(summary.get("reclaimed_image_bytes_estimate") or 0),
        "reclaimed_file_bytes": int(summary.get("reclaimed_file_bytes") or 0),
        "reclaimed_image_bytes_estimate": int(summary.get("reclaimed_image_bytes_estimate") or 0),
        "fs_free_delta_bytes": fs_free_delta_bytes,
        "removed_images": int(summary.get("removed_images") or 0),
        "removed_backup_sets": int(summary.get("removed_backup_sets") or 0),
        "created_backup_sets": int(summary.get("created_backup_sets") or 0),
        "removed_temp_files": int(summary.get("removed_temp_files") or 0),
        "error_count": len(summary.get("errors") or []),
        "error_codes": sorted({
            str(e).split(":", 1)[0] for e in (summary.get("errors") or [])
        })[:10],
        "skipped_categories": list(summary.get("skipped_categories") or []),
        "verified_sets": status["managed"]["backups"]["verified_sets"],
        "complete_restore_sets": status["managed"]["backups"]["complete_restore_sets"],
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
    state_dir: Path | None = None,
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
    state_dir = state_dir or (Path(compose).parent / "state")
    docker = docker or Docker()
    now = now or _now()
    backup_dir = Path(backup_dir)
    data_dir = Path(data_dir)
    state_dir = Path(state_dir)
    status_path = state_dir / "storage-status.json"
    audit_path = state_dir / "storage-audit.json"
    lock_handle = None
    if apply and not lock_held:
        gid = None
        try:
            gid = data_dir.stat().st_gid
        except OSError:
            gid = None
        try:
            lock_handle = acquire_state_lock(state_dir, create=True, gid=gid)
        except LockUnavailable as exc:
            return {
                "ok": False,
                "locked": True,
                "apply": True,
                "mode": mode,
                "error": str(exc),
            }
    elif state_dir.exists():
        _check_private_dir(state_dir)
    try:
        ctx = _collect(
            docker=docker,
            compose=compose,
            service=service,
            db=db,
            backup_dir=backup_dir,
            data_dir=data_dir,
            state_dir=state_dir,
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
                    "cache_action": plan["cache"]["action"],
                    "remove_images_protected": plan["images"].get("protected", {}),
                    "backup_protected": plan["backups"].get("protected", {}),
                    "restore_sets": plan["restore_sets"],
                    "restore_drill_verified": plan["restore_drill_verified"],
                    "material_unverified_sets": plan["material_unverified_sets"],
                    "deletion_blocked": plan["deletion_blocked"],
                    "ledger_over_budget": bool(ctx["ledger"]["over_budget"]) if ctx.get("ledger") else None,
                    "images_delete_allowed": bool(plan["images"].get("delete_allowed")),
                },
                "status": status,
                "status_path": str(status_path),
            }

        before_fs = ctx["fs"]
        summary = _execute_plan(
            ctx=ctx,
            plan=plan,
            policy=policy,
            docker=docker,
            compose=compose,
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
            state_dir=state_dir,
            policy=policy,
            now=_now(),
            verify_hash=True,
        )
        fs_delta = int(after["fs"]["free_bytes"]) - int(before_fs["free_bytes"])
        summary["fs_free_delta_bytes"] = fs_delta
        summary["reclaimed_bytes"] = (
            int(summary.get("reclaimed_file_bytes") or 0)
            + int(summary.get("reclaimed_image_bytes_estimate") or 0)
        )
        errors = summary.get("errors") or []
        actions = (
            summary.get("created_backup_sets", 0)
            + summary.get("removed_backup_sets", 0)
            + summary.get("removed_images", 0)
            + summary.get("removed_temp_files", 0)
        )
        if summary.get("backup_create_failed"):
            outcome = "blocked"
        elif errors:
            outcome = "partial" if actions else "failed"
        elif actions == 0:
            outcome = "no_op"
        else:
            outcome = "completed"
        summary["outcome"] = outcome
        blocked_extra: list[str] = []
        warnings_extra: list[str] = []
        if summary.get("backup_create_failed"):
            blocked_extra.append("backup_create_failed")
        if errors:
            warnings_extra.append("maintenance_incomplete")
        if not db.is_file():
            blocked_extra.append("database_missing")
        if not after["inv"].available:
            blocked_extra.append("docker_unavailable")
        status = _build_status(
            after,
            policy=policy,
            apply=True,
            last_run=None,
            blocked_extra=blocked_extra,
            warnings_extra=warnings_extra,
        )
        action_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{mode}"
        entry = _audit_entry(
            now=now,
            mode=mode,
            apply=True,
            status=status,
            summary=summary,
            action_id=action_id,
            outcome=outcome,
            fs_free_delta_bytes=fs_delta,
        )
        status["last_run"] = {
            "at": entry["at"],
            "action_id": action_id,
            "mode": entry["mode"],
            "source": entry["mode"],
            "applied": True,
            "outcome": outcome,
            "status": entry["status"],
            "reclaimed_bytes": entry["reclaimed_bytes"],
            "reclaimed_file_bytes": entry["reclaimed_file_bytes"],
            "reclaimed_image_bytes_estimate": entry["reclaimed_image_bytes_estimate"],
            "fs_free_delta_bytes": fs_delta,
            "removed_images": entry["removed_images"],
            "removed_backup_sets": entry["removed_backup_sets"],
            "created_backup_sets": entry["created_backup_sets"],
            "removed_temp_files": entry["removed_temp_files"],
            "error_count": entry["error_count"],
        }
        gid = None
        try:
            gid = os.stat(state_dir).st_gid
        except OSError:
            gid = None
        write_error = None
        try:
            _atomic_write_json(status_path, status, mode=0o640, gid=gid, max_bytes=policy.status_max_bytes)
            _write_audit(audit_path, entry, policy, gid)
        except Exception as exc:
            write_error = f"status_write_failed: {str(exc)[:160]}"
        return {
            "ok": not blocked_extra and not errors and write_error is None,
            "locked": False,
            "apply": True,
            "mode": mode,
            "outcome": outcome,
            "action_id": action_id,
            "summary": summary,
            "status": status,
            "status_path": str(status_path),
            "audit_path": str(audit_path),
            **({"error": write_error} if write_error else {}),
        }
    finally:
        if lock_handle is not None:
            release_state_lock(lock_handle)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="tg-copy storage lifecycle maintenance (dry-run by default)")
    parser.add_argument("--compose", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--state-dir", type=Path, help="trusted operator-owned state directory (default: <compose dir>/state)")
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
            state_dir=args.state_dir,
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
