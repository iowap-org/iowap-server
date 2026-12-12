"""T-280: task-submit write gate — POST /relay/v2/dashboard/api/task-submit
gates ``tasks:create`` (was: ``dashboard:view`` only).

The dashboard submit endpoint creates tasks (task-simple semantics) but was
gated on ``dashboard:view`` alone, so a viewer session (``dashboard:view`` +
``nodes:view`` + ``tasks:view``, no ``tasks:create``) could submit tasks from
a node page. RBAC seed: ``grp_user`` holds ``perm_tasks_create`` (core/db.py),
``grp_viewer`` does not; ``grp_admin`` holds every permission and the master
session bypasses permission checks wholesale (api/v2/security.py).

No schema change: ``tasks:create`` already exists as a seeded permission; the
fix adds the gate check on the dashboard submit path only. The node-token
submit endpoint (``/relay/v2/scheduler/task-simple``) is untouched — it
authenticates nodes via bearer tokens, never dashboard sessions.

Fixture pattern follows tests/test_t229_priority_claim.py (fresh_db autouse
fixture with a temp database and pinned heartbeat settings, TestClient,
register/approve chain keeps the submitted capability real in the registry —
the ``/task-simple`` capability check passes and the tests isolate the RBAC
dimension). User sessions are planted via ``sign_user_cookie`` for users
created through ``create_user`` (T-193 pattern).
"""

import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

os.environ["RELAY_DB_PATH"] = ""

from relay_server.api.v2.auth import limiter as auth_limiter
from relay_server.config import settings
from relay_server.core.auth import generate_secret, hash_secret
from relay_server.core.db import get_conn, init_db, q
from relay_server.core.events import event_bus
from relay_server.core.session import generate_csrf_token, sign_user_cookie
from relay_server.core.users import create_user
from relay_server.main import app

BASE = "/relay/v2/dashboard/api/task-submit"
CAP = "t280.cap"


@pytest.fixture(autouse=True)
def fresh_db():
    """Use a temporary database per test (visibility-test pattern)."""
    with tempfile.TemporaryDirectory() as tmp:
        settings.db_path = Path(tmp) / "t280.db"
        # Pin the defaults (see test_t229 fixture comment): shrinking
        # heartbeat windows make multi-step register/approve chains flaky.
        settings.heartbeat_interval_seconds = 10
        settings.heartbeat_timeout_multiplier = 5
        settings.session_cookie_secure = False
        auth_limiter.reset()
        event_bus.clear()
        init_db()
        yield
        event_bus.clear()


client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)


# ── helpers ──────────────────────────────────────────────────────────────


def _seed_admin() -> str:
    # register-admin accepts ONLY seed_id "master" (core/auth.py:277)
    secret = generate_secret("adm_")
    conn = get_conn()
    conn.execute(
        q(
            "INSERT INTO admin_seeds (seed_id, seed_hash, role, created_at)"
            " VALUES (?, ?, ?, ?)",
            ("master", hash_secret(secret), "admin", "2026-01-01T00:00:00+00:00"),
        )
    )
    conn.commit()
    conn.close()
    return secret


def _register_admin(secret: str) -> tuple[str, str]:
    r = client.post(
        "/relay/v2/auth/register-admin",
        json={
            "node_name": "Admin T280",
            "bootstrap_secret": secret,
            "capabilities": [{"name": "admin", "version": "1.0.0"}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    return body["node_id"], body["token"]


def _register_worker(name: str, capabilities: list) -> tuple[str, str]:
    r = client.post(
        "/relay/v2/auth/register",
        json={
            "node_name": name,
            "endpoint": "http://localhost:9001",
            "capabilities": capabilities,
            "role": "service",
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    return body["node_id"], body["token"]


def _approve(admin_token: str, worker_id: str, caps: list) -> str:
    r = client.post(
        f"/relay/v2/admin/nodes/{worker_id}/approve",
        json={"role": "service", "capabilities": caps},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _seed_capability() -> None:
    """Register + approve a node holding CAP (real in the registry)."""
    _admin_id, admin_token = _register_admin(_seed_admin())
    holder_id, _pending = _register_worker(
        "t280-holder", [{"name": CAP, "version": "1.0.0"}]
    )
    _approve(admin_token, holder_id, [{"name": CAP, "version": "1.0.0"}])


def _user_cookie(group: str) -> str:
    """Create a human user in ``group`` and return their signed session."""
    info = create_user(
        f"t280-{group}",
        "t280-Orbital-Fenwick-42",
        [group],
        force_password_change=False,
    )
    return sign_user_cookie(
        {"user_id": info["user_id"], "username": info["username"]}
    )


def _plant(cookie: str) -> None:
    # httpx stores cookies for single-label hosts under "<host>.local"
    # (tests/test_dashboard_auth_details.py pattern).
    client.cookies.set("relay_user", cookie, domain="testserver.local")


def _csrf_headers() -> dict:
    token = generate_csrf_token()
    client.cookies.set("relay_csrf", token, domain="testserver.local")
    return {"X-CSRF-Token": token}


def _submit():
    return client.post(
        BASE,
        json={"capability": CAP, "payload": {"k": "v"}},
        headers=_csrf_headers(),
    )


def _task_count() -> int:
    conn = get_conn()
    try:
        row = conn.execute(q("SELECT COUNT(*) AS c FROM tasks")).fetchone()
        return row["c"] if row is not None else 0
    finally:
        conn.close()


# ── the gate ──


def test_viewer_session_cannot_submit():
    """Viewer (dashboard:view, no tasks:create) → 403, nothing created."""
    _seed_capability()
    _plant(_user_cookie("viewer"))
    r = _submit()
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "Missing permission: tasks:create"
    assert _task_count() == 0


def test_user_group_still_submits():
    """grp_user (tasks:create seeded) → unchanged 200, task created."""
    _seed_capability()
    _plant(_user_cookie("user"))
    r = _submit()
    assert r.status_code == 200, r.text
    assert r.json().get("task_id")
    assert _task_count() == 1


def test_admin_group_user_still_submits():
    """grp_admin (all permissions) → unchanged 200."""
    _seed_capability()
    _plant(_user_cookie("admin"))
    r = _submit()
    assert r.status_code == 200, r.text
    assert _task_count() == 1


def test_master_session_bypasses_gate():
    """__master__ bypasses permission checks → unchanged 200."""
    _seed_capability()
    _plant(sign_user_cookie({"user_id": "__master__", "username": "master"}))
    r = _submit()
    assert r.status_code == 200, r.text
    assert _task_count() == 1
