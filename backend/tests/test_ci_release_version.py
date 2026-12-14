from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_version.py"
spec = importlib.util.spec_from_file_location("release_version", MODULE_PATH)
assert spec and spec.loader
release_version = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_version)


def test_empty_input_uses_the_project_version() -> None:
    assert release_version.resolve_version(
        input_version="", project="0.1.18"
    ) == "0.1.18"


def test_matching_input_and_tag_are_accepted() -> None:
    assert release_version.resolve_version(
        input_version="0.1.18",
        project="0.1.18",
        ref_type="tag",
        ref_name="v0.1.18",
    ) == "0.1.18"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"input_version": "0.1.17", "project": "0.1.18"},
        {"input_version": "0.1.18", "project": "0.1.18", "ref_type": "tag", "ref_name": "v0.1.17"},
        {"input_version": "not-a-version", "project": "0.1.18"},
    ],
)
def test_mismatches_fail_closed(kwargs: dict[str, str]) -> None:
    with pytest.raises(release_version.VersionError):
        release_version.resolve_version(**kwargs)


def test_branch_does_not_require_a_tag() -> None:
    assert release_version.resolve_version(
        input_version="", project="0.1.18", ref_type="branch", ref_name="main"
    ) == "0.1.18"
