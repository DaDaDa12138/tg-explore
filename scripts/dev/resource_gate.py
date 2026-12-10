#!/usr/bin/env python3
"""Local resource admission for test/build entry points.

The gate is intentionally boring: it measures the host and the scratch
filesystem, then says whether this checkout may start a significant local
task.  It does not change global limits and it never kills other processes.
Exit codes: 0 allowed/remote-only decision, 2 blocked, 3 invalid invocation.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

PROFILES = {
    # mode: (estimated peak MiB, scratch required MiB)
    "light": (128, 512),
    "lint": (512, 1024),
    "frontend": (768, 1024),
    "test": (1280, 5120),
    "full": (1536, 5120),
    "pre-push": (1536, 5120),
}
RESERVE_FLOOR_MIB = 1024
TMP_FLOOR_MIB = 256
INODE_FLOOR_PCT = 10.0


def _meminfo() -> tuple[int, int]:
    values: dict[str, int] = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, _, rest = line.partition(":")
        if rest:
            values[key] = int(rest.split()[0])  # KiB
    total = values.get("MemTotal", 0) // 1024
    available = values.get("MemAvailable", 0) // 1024
    return total, available


def _disk_stats(path: Path) -> dict:
    # Never create the scratch directory from a read-only admission check.
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    st = os.statvfs(probe)
    inode_total = st.f_files or 0
    inode_free = st.f_ffree or 0
    return {
        "path": str(path.resolve()),
        "free_mib": usage.free // (1024 * 1024),
        "total_mib": usage.total // (1024 * 1024),
        "inode_free_pct": (100.0 * inode_free / inode_total) if inode_total else 100.0,
    }


def _load1() -> float:
    try:
        return float(os.getloadavg()[0])
    except (AttributeError, OSError):
        return 0.0


def evaluate(mode: str, project: Path, scratch: Path, force: bool = False) -> dict:
    if mode not in PROFILES:
        raise ValueError(f"unknown mode {mode!r}")
    total_mib, available_mib = _meminfo()
    reserve_mib = max(RESERVE_FLOOR_MIB, int(total_mib * 0.20))
    peak_mib, scratch_mib = PROFILES[mode]
    project_disk = _disk_stats(project)
    scratch_disk = _disk_stats(scratch)
    tmp_disk = _disk_stats(Path("/tmp"))
    load1 = _load1()
    cpus = os.cpu_count() or 1

    reasons: list[str] = []
    warnings: list[str] = []
    if available_mib < reserve_mib:
        reasons.append(
            f"MemAvailable {available_mib} MiB is below reserve {reserve_mib} MiB"
        )
    elif available_mib - reserve_mib < peak_mib:
        reasons.append(
            f"MemAvailable {available_mib} MiB - reserve {reserve_mib} MiB "
            f"< estimated peak {peak_mib} MiB"
        )
    if scratch_disk["free_mib"] < scratch_mib:
        reasons.append(
            f"scratch {scratch_disk['path']} free {scratch_disk['free_mib']} MiB "
            f"< {scratch_mib} MiB"
        )
    if project_disk["free_mib"] < 5120:
        reasons.append(f"project filesystem free {project_disk['free_mib']} MiB < 5120 MiB")
    if scratch_disk["inode_free_pct"] < INODE_FLOOR_PCT:
        reasons.append(
            f"scratch inode free {scratch_disk['inode_free_pct']:.1f}% < {INODE_FLOOR_PCT:.0f}%"
        )
    if load1 > max(2.0, cpus * 0.75):
        reasons.append(f"load1 {load1:.2f} is above the local heavy-task ceiling")
    if tmp_disk["free_mib"] < TMP_FLOOR_MIB:
        warnings.append(
            f"/tmp free {tmp_disk['free_mib']} MiB < {TMP_FLOOR_MIB} MiB; "
            "tests must use the project scratch, not /tmp"
        )

    if force:
        reasons = []
        warnings.append("TGCOPY_RESOURCE_FORCE=1: admission checks overridden")
    allowed = not reasons
    if mode == "pre-push" and allowed and os.environ.get("TGCOPY_LOCAL_HEAVY") != "1":
        decision = "REMOTE_CI_REQUIRED"
        allowed = False
    else:
        decision = "LOCAL_HEAVY_ALLOWED" if allowed else "BLOCKED_RESOURCE"
    return {
        "mode": mode,
        "decision": decision,
        "allowed": allowed,
        "reasons": reasons,
        "warnings": warnings,
        "mem_total_mib": total_mib,
        "mem_available_mib": available_mib,
        "reserve_mib": reserve_mib,
        "peak_mib": peak_mib,
        "load1": load1,
        "cpus": cpus,
        "project_disk": project_disk,
        "scratch_disk": scratch_disk,
        "tmp_disk": tmp_disk,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=sorted(PROFILES), default="test")
    parser.add_argument("--project", default=".")
    parser.add_argument("--scratch", default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    project = Path(args.project).resolve()
    raw_scratch = Path(args.scratch or project / ".tmp" / "pytest")
    if raw_scratch.is_symlink():
        print(f"BLOCKED_RESOURCE: scratch {raw_scratch} is a symlink", file=sys.stderr)
        return 3
    scratch = raw_scratch.resolve()
    if project not in scratch.parents:
        print(f"BLOCKED_RESOURCE: scratch {scratch} is outside project {project}", file=sys.stderr)
        return 3
    if scratch.exists() and not scratch.is_dir():
        print(f"BLOCKED_RESOURCE: scratch {scratch} is not a directory", file=sys.stderr)
        return 3
    try:
        result = evaluate(args.mode, project, scratch, force=args.force)
    except ValueError as exc:
        print(f"BLOCKED_RESOURCE: {exc}", file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"{result['decision']}: mem={result['mem_available_mib']}MiB/"
            f"{result['mem_total_mib']}MiB reserve={result['reserve_mib']}MiB "
            f"peak={result['peak_mib']}MiB scratch={result['scratch_disk']['path']} "
            f"free={result['scratch_disk']['free_mib']}MiB"
        )
        for reason in result["reasons"]:
            print(f"  blocked: {reason}", file=sys.stderr)
        for warning in result["warnings"]:
            print(f"  warning: {warning}", file=sys.stderr)
    return 0 if result["allowed"] else 2


if __name__ == "__main__":
    sys.exit(main())
