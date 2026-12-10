"""AUD-005: compose must not shadow deploy/.env with literal defaults."""

from __future__ import annotations

import pathlib
import re

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
COMPOSES = (ROOT / "docker-compose.yml", ROOT / "deploy" / "docker-compose.yml")
EXAMPLE = ROOT / "deploy" / ".env.example"
# Safety policy, not a tunable: the catalog never writes into watch roots.
FORCED = {"LIBRARY_WRITE_ENABLED": "false"}
INTERPOLATION = re.compile(r"^\$\{(?P<name>[A-Z0-9_]+):-(?P<default>.*)\}$")


def _library_env(path: pathlib.Path) -> dict[str, str]:
    data = yaml.safe_load(path.read_text())
    env = data["services"]["tg-copy"]["environment"]
    return {key: str(value) for key, value in env.items() if key.startswith("LIBRARY_")}


@pytest.mark.parametrize("path", COMPOSES, ids=lambda p: p.parent.name or "root")
def test_every_library_tunable_reads_the_env_file(path: pathlib.Path) -> None:
    for key, value in _library_env(path).items():
        if key in FORCED:
            assert value == FORCED[key], f"{key} must stay forced, not {value!r}"
            continue
        match = INTERPOLATION.match(value)
        assert match is not None, f"{key} is a literal, deploy/.env cannot change it"
        assert match.group("name") == key


def test_env_example_values_are_the_compose_defaults() -> None:
    defaults: dict[str, str] = {}
    for path in COMPOSES:
        for key, value in _library_env(path).items():
            match = INTERPOLATION.match(value)
            if match is not None:
                # The two stacks ship different dev/prod defaults on purpose;
                # only deploy/ is documented by .env.example.
                if path.parent.name == "deploy":
                    defaults[key] = match.group("default")
    defaults.update(FORCED)
    example: dict[str, str] = {}
    for line in EXAMPLE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.startswith("LIBRARY_"):
            example[key] = value
    assert example, "deploy/.env.example lost its library section"
    assert set(example) == set(defaults), "documented keys and compose keys drifted"
    for key, value in example.items():
        assert value == defaults[key], f"{key} in .env.example means something else"
