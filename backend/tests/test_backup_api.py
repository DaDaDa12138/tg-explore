"""The backup endpoints: list what the rotation wrote, fetch it, never drop it."""
from __future__ import annotations


def test_the_backup_list_starts_empty(client, admin):
    body = client.get("/api/system/backups").json()

    assert body["items"] == []
    assert body["enabled"] is True
    assert body["keep"] == 14
    assert body["total_bytes"] == 0
    assert body["state"]["last_run"] is None


def test_a_manual_backup_is_listed_and_downloadable(client, admin):
    created = client.post("/api/system/backups", headers={"x-csrf-token": admin})
    assert created.status_code == 200, created.text
    name = created.json()["file"]["name"]

    listed = client.get("/api/system/backups").json()
    assert [item["name"] for item in listed["items"]] == [name]
    assert listed["total_bytes"] > 0
    assert listed["state"]["last_file"] == name

    got = client.get(f"/api/system/backups/{name}")
    assert got.status_code == 200
    assert got.content.startswith(b"SQLite format 3\x00")


def test_the_info_panel_reports_the_last_copy(client, admin):
    created = client.post("/api/system/backups", headers={"x-csrf-token": admin})
    name = created.json()["file"]["name"]

    body = client.get("/api/system/info").json()

    assert body["backups"]["last_file"] == name
    assert body["backups"]["last_error"] is None


def test_a_name_the_rotation_did_not_write_is_not_served(client, admin):
    assert client.get("/api/system/backups/notes.txt").status_code == 404
    assert client.get("/api/system/backups/tgcopy-manual.db").status_code == 404


def test_the_app_refuses_to_delete_a_managed_copy(client, admin):
    created = client.post("/api/system/backups", headers={"x-csrf-token": admin})
    name = created.json()["file"]["name"]

    response = client.delete(f"/api/system/backups/{name}", headers={"x-csrf-token": admin})

    assert response.status_code == 409
    assert "主机存储策略" in response.json()["detail"]
    assert [item["name"] for item in client.get("/api/system/backups").json()["items"]] == [name]
    # A name that was never written is still a plain 404.
    assert client.delete("/api/system/backups/tgcopy-20200101-000000.db", headers={"x-csrf-token": admin}).status_code == 404

def test_a_restart_does_not_hide_the_copies_already_on_disk(client, admin, settings):
    from app.obs import backup as backup_store

    root = backup_store.folder(settings)
    root.mkdir(parents=True, exist_ok=True)
    name = "tgcopy-20261031-120000.db"
    (root / name).write_bytes(b"SQLite format 3\x00" + b"\x00" * 64)

    body = client.get("/api/system/backups").json()

    # The schedule has not run in this process, but the file is still the truth:
    # claiming "never ran" next to a full folder is what the fallback avoids.
    assert [item["name"] for item in body["items"]] == [name]
    assert body["state"]["last_file"] == name
    assert body["state"]["last_run"] == body["items"][0]["at"]

def test_the_system_page_reports_the_same_copy(client, admin, settings):
    from app.obs import backup as backup_store

    root = backup_store.folder(settings)
    root.mkdir(parents=True, exist_ok=True)
    name = "tgcopy-20261031-120500.db"
    (root / name).write_bytes(b"SQLite format 3\x00" + b"\x00" * 64)

    body = client.get("/api/system/info").json()

    # The diagnostics page reads this field, and it used to say "never ran" after
    # every restart while the folder held a dozen copies.
    assert body["backups"]["last_file"] == name
    assert body["backups"]["last_run"]



def test_backup_download_is_single_flight(client, admin, monkeypatch):
    from app.api import routes_system

    class BusyGuard:
        def locked(self):
            return True

    monkeypatch.setattr(routes_system, "_download_guard", BusyGuard())
    response = client.get("/api/system/backup")
    assert response.status_code == 429
    assert "另一个备份下载正在生成" in response.json()["detail"]
