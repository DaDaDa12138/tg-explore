"""The installed app needs a manifest, a worker and honest cache headers."""
from __future__ import annotations

import pytest
from app.main import create_app
from fastapi.testclient import TestClient


@pytest.fixture
def dist(tmp_path):
    """A stand-in for frontend/dist, laid out the way Vite leaves it."""
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<!doctype html><title>shell</title>", encoding="utf-8")
    (root / "manifest.webmanifest").write_text('{"name": "tg-copy"}', encoding="utf-8")
    (root / "sw.js").write_text("self.addEventListener(\"fetch\", () => {});", encoding="utf-8")
    (root / "assets" / "app-abc123.js").write_text("console.log(1);", encoding="utf-8")
    return root


@pytest.fixture
def web(settings, dist):
    configured = settings.model_copy(update={"static_dir": dist})
    application = create_app(configured)
    with TestClient(application) as client:
        yield client


def test_the_manifest_is_served_with_its_own_type(web):
    response = web.get("/manifest.webmanifest")
    assert response.status_code == 200
    # Python has no default entry for .webmanifest: without add_type() the
    # browser receives application/octet-stream and refuses to install.
    assert response.headers["content-type"].startswith("application/manifest+json")
    assert response.json()["name"] == "tg-copy"


def test_the_worker_is_never_pinned_in_a_browser_cache(web):
    response = web.get("/sw.js")
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]


def test_the_shell_is_revalidated_and_hashed_bundles_are_kept(web):
    shell = web.get("/")
    assert shell.status_code == 200
    assert "no-store" in shell.headers["cache-control"]
    bundle = web.get("/assets/app-abc123.js")
    assert "immutable" in bundle.headers["cache-control"]


def test_a_deep_link_falls_back_to_the_shell(web):
    response = web.get("/routes/7")
    assert response.status_code == 200
    assert "shell" in response.text


@pytest.mark.parametrize("path", ["/.git/config", "/.env", "/foo/.bar"])
def test_dotfiles_do_not_fall_back_to_the_shell(web, path):
    response = web.get(path)
    assert response.status_code == 404
