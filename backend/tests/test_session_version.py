"""Session revocation: a bumped session_version invalidates cookies already issued.

The session cookie is a signed, stateless token, so without this column logout only
deleted the browser's copy: a stolen cookie (or a second browser) kept working for the
full seven days. The version turns the token into a revocable one.
"""
from __future__ import annotations

from app.db.models import AdminUser, Base
from app.db.session import Database
from app.security.auth import AuthService
from app.utils import now
from sqlalchemy import select


def test_the_cookie_carries_the_version_it_was_signed_with():
    auth = AuthService("secret", max_age=3600)
    token = auth.issue_session(42, 3)
    assert auth.read_session(token) == 42
    assert auth.read_session_version(token) == 3
    # A cookie signed by the previous release has no version field and must keep
    # working until the first logout bumps the column.
    assert auth.read_session_version(auth._serializer.dumps({"uid": 42})) == 0
    assert auth.read_session_version(None) == 0
    assert auth.read_session_version(token + "x") == 0


async def test_an_existing_database_gets_the_session_version_column(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/legacy.db")
    try:
        # A database from before Alembic existed: the tables are there, but no
        # alembic_version row tells the migrator where it stands.
        async with database.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with database.write() as session:
            session.add(AdminUser(username="admin", password_hash="x", last_login_at=now()))
        # The shape of a database created before the column existed.
        async with database.engine.begin() as conn:
            await conn.exec_driver_sql("ALTER TABLE admin_users DROP COLUMN session_version")

        await database.migrate()

        async with database.engine.connect() as conn:
            columns = {row[1]: row[4] for row in (await conn.exec_driver_sql("PRAGMA table_info(admin_users)")).all()}
        assert "session_version" in columns
        async with database.read() as session:
            user = (await session.scalars(select(AdminUser))).one()
        assert user.session_version == 0
    finally:
        await database.close()


def test_logout_revokes_a_cookie_the_browser_kept(client):
    client.post("/api/auth/setup", json={"username": "admin", "password": "supersecret123"})
    stolen = client.cookies.get("tgc_session")
    csrf = client.cookies.get("tgc_csrf")
    assert stolen and csrf

    assert client.post("/api/auth/logout", headers={"x-csrf-token": csrf}).status_code == 200

    # Replaying the captured cookie must fail even though it is still validly signed.
    client.cookies.set("tgc_session", stolen)
    client.cookies.set("tgc_csrf", csrf)
    me = client.get("/api/auth/me")
    assert me.status_code == 401
    assert me.json()["detail"]["code"] == "SESSION_REVOKED"
    assert client.get("/api/auth/state").json()["authenticated"] is False


def test_login_after_logout_issues_a_cookie_with_the_new_version(client):
    client.post("/api/auth/setup", json={"username": "admin", "password": "supersecret123"})
    first = client.cookies.get("tgc_session")
    client.post("/api/auth/logout", headers={"x-csrf-token": client.cookies.get("tgc_csrf")})
    client.post("/api/auth/login", json={"username": "admin", "password": "supersecret123"})

    second = client.cookies.get("tgc_session")
    assert second and second != first
    assert client.get("/api/auth/me").status_code == 200

    # The pre-logout cookie stays dead: the version is on the account, not in the jar.
    client.cookies.set("tgc_session", first)
    assert client.get("/api/auth/me").status_code == 401


def test_enabling_two_factor_keeps_the_browser_that_enabled_it(client):
    from app.security import totp

    client.post("/api/auth/setup", json={"username": "admin", "password": "supersecret123"})
    csrf = client.cookies.get("tgc_csrf")
    secret = client.post("/api/auth/totp/setup", headers={"x-csrf-token": csrf}).json()["secret"]
    enabled = client.post(
        "/api/auth/totp/enable", json={"code": totp.code_at(secret)}, headers={"x-csrf-token": csrf}
    )
    assert enabled.status_code == 200, enabled.text
    # The bump would otherwise log the operator out of the page they are standing on.
    assert client.get("/api/auth/me").status_code == 200
