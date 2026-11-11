"""The theme tokens are a contract: text must stay readable in both modes."""
from __future__ import annotations

import colorsys
import re
from pathlib import Path

CSS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "index.css"
TEXT = CSS.read_text(encoding="utf-8")


def _tokens(selector: str) -> dict[str, str]:
    match = re.search(rf"{re.escape(selector)}\s*\{{(.*?)\}}", TEXT, re.S)
    assert match, f"missing {selector} block"
    return {item.group(1): item.group(2).strip() for item in re.finditer(r"--([\w-]+):\s*([^;]+);", match.group(1))}


def _rgb(token: str) -> tuple[float, float, float]:
    match = re.fullmatch(r"([\d.]+)\s+([\d.]+)%\s+([\d.]+)%", token)
    assert match, f"not an HSL token: {token}"
    hue, saturation, lightness = (float(value) for value in match.groups())
    return colorsys.hls_to_rgb(hue / 360, lightness / 100, saturation / 100)


def _hex_rgb(value: str) -> tuple[float, float, float]:
    value = value.lstrip("#")
    return tuple(int(value[index : index + 2], 16) / 255 for index in (0, 2, 4))  # type: ignore[return-value]


def _luminance(rgb: tuple[float, float, float]) -> float:
    channels = [channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4 for channel in rgb]
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast(first: tuple[float, float, float], second: tuple[float, float, float]) -> float:
    lighter, darker = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def _blend(foreground: tuple[float, float, float], background: tuple[float, float, float], alpha: float):
    return tuple(foreground[index] * alpha + background[index] * (1 - alpha) for index in range(3))


def _ratio(tokens: dict[str, str], foreground: str, background: str) -> float:
    return _contrast(_rgb(tokens[foreground]), _rgb(tokens[background]))


def _tint(tokens: dict[str, str], name: str, base: str = "surface") -> tuple[float, float, float]:
    return _blend(_rgb(tokens[name]), _rgb(tokens[base]), 0.1)


def test_light_text_tokens_meet_wcag_aa():
    tokens = _tokens(":root")

    for name in ("fg", "fg-muted", "fg-subtle", "primary", "success", "warn", "info", "danger"):
        assert _ratio(tokens, name, "surface") >= 4.5, name

    assert _contrast(_rgb(tokens["primary-fg"]), _rgb(tokens["primary"])) >= 4.5
    for name in ("primary", "success", "warn", "info", "danger"):
        assert _contrast(_rgb(tokens[name]), _tint(tokens, name)) >= 4.5, f"{name} on its 10% tint"


def test_light_control_edges_meet_wcag_non_text_contrast():
    tokens = _tokens(":root")

    for base in ("surface", "surface-2", "bg"):
        assert _contrast(_rgb(tokens["border-control"]), _rgb(tokens[base])) >= 3.0, base
    ring = _blend(_rgb(tokens["ring"]), _rgb(tokens["surface"]), 0.75)
    assert _contrast(ring, _rgb(tokens["surface"])) >= 3.0


def test_dark_text_tokens_meet_wcag_aa():
    tokens = _tokens(".dark")

    for name in ("fg", "fg-muted", "fg-subtle", "primary", "success", "warn", "info", "danger"):
        assert _ratio(tokens, name, "surface") >= 4.5, name

    assert _contrast(_rgb(tokens["primary-fg"]), _rgb(tokens["primary"])) >= 4.5


def test_dark_control_edges_meet_wcag_non_text_contrast():
    tokens = _tokens(".dark")

    for base in ("surface", "surface-2", "bg"):
        assert _contrast(_rgb(tokens["border-control"]), _rgb(tokens[base])) >= 3.0, base
    ring = _blend(_rgb(tokens["ring"]), _rgb(tokens["surface"]), 0.75)
    assert _contrast(ring, _rgb(tokens["surface"])) >= 3.0


def test_the_qr_code_has_its_own_readable_light_surface():
    background = re.search(r"--color-qr-bg:\s*(#[0-9a-fA-F]{6})", TEXT)
    foreground = re.search(r"--color-qr-fg:\s*(#[0-9a-fA-F]{6})", TEXT)
    assert background and foreground

    assert _contrast(_hex_rgb(foreground.group(1)), _hex_rgb(background.group(1))) >= 4.5
