#!/usr/bin/env python3
"""Resolve and validate the image version before an expensive build.

The release workflow used to carry a stale ``0.1.0-rc.4`` default, which
produced a mislabelled image even when the source tree said 0.1.17.  This
module is the single, testable gate: the explicit input (if any), the project
version and an annotated tag must agree.  It never guesses from a branch name.
"""
from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")


class VersionError(ValueError):
    """A version that must stop the workflow before a build starts."""


def project_version(path: Path) -> str:
    try:
        data = tomllib.loads(path.read_text("utf-8"))
        value = str(data["project"]["version"]).strip()
    except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError) as exc:
        raise VersionError(f"cannot read project version from {path}: {exc}") from exc
    return validate(value, "project version")


def validate(value: str, source: str) -> str:
    value = value.strip()
    if not value:
        raise VersionError(f"{source} is empty")
    if not VERSION_RE.fullmatch(value):
        raise VersionError(f"{source} is not a version: {value!r}")
    return value


def resolve_version(
    *,
    input_version: str,
    project: str,
    ref_type: str = "",
    ref_name: str = "",
) -> str:
    """Return the one version to build, or raise before any Docker work."""
    source = validate(project, "project version")
    explicit = input_version.strip()
    if explicit:
        explicit = validate(explicit, "workflow input")
        if explicit != source:
            raise VersionError(
                f"workflow input {explicit!r} does not match project version {source!r}"
            )
    if ref_type == "tag":
        tag = ref_name.strip()
        tag_version = tag[1:] if tag.startswith("v") else tag
        if not tag_version:
            raise VersionError("tag ref has no version")
        tag_version = validate(tag_version, "tag")
        if tag_version != source:
            raise VersionError(
                f"tag {tag!r} does not match project version {source!r}"
            )
    return source


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default="")
    parser.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    parser.add_argument("--ref-type", default="")
    parser.add_argument("--ref-name", default="")
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args(argv)
    try:
        version = resolve_version(
            input_version=args.input,
            project=project_version(args.pyproject),
            ref_type=args.ref_type,
            ref_name=args.ref_name,
        )
    except VersionError as exc:
        print(f"release-version: {exc}", file=sys.stderr)
        return 2
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as handle:
            handle.write(f"version={version}\n")
    print(version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
