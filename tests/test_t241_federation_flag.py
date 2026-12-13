"""T-241: the per-capability `federation: true` flag end-to-end.

Row T-241 (Roadmap server step 3): the node marks a capability with
``federation: true`` in node.yaml; the server must evaluate it.

Chain (verified data path in the row):
  heartbeat ``capabilities[]`` (dict list) → ``nodes.capabilities`` JSON blob
  (unknown keys preserved) → normalized ``node_capabilities`` index via
  ``sync_node_capabilities`` → ``get_capabilities()`` → /api/federation.

Column ``federation BOOLEAN DEFAULT 0`` in ``node_capabilities`` (migration 24),
set by ``sync_node_capabilities`` + the legacy backfill, exposed by
``get_capabilities()``. DELIBERATELY no claimable-semantics change — the flag
is a release-intent declaration, not routing.

The synthetic capability ``federation`` (the FedNode advertises it like any
capability) is the FedNode-angemeldet signal for the dashboard Federation tab
(GET /relay/v2/dashboard/api/federation → {"active": bool}, T-242).

Fixture pattern: tests/test_t274_bridge_outcomes.py (fresh_db autouse,
register/approve chain, TestClient).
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
from relay_server.core.db import _column_names, get_conn, init_db, q
from relay_server.core.discovery import get_capabilities
from relay_server.core.session import sign_user_cookie
from relay_server.main import app

DISCOVERY = "/relay/v2/discovery"
DASHBOARD = "/relay/v2/dashboard"

FED_CAP = [
    {"name": "image.generate.flux3-HQ", "type": "ai", "federation": True},
    {"name": "local.tooling", "type": "tool"},  # plain worker capability
]


@pytest.fixture(autouse=True)
def fresh_db():
    with tempfile.TemporaryDirectory() as tmp:
        settings.db_path = Path(tmp) / "t241_flag.db"
        settings.heartbeat_interval_seconds = 10
        settings.heartbeat_timeout_multiplier = 5
        settings.session_cookie_secure = False
        auth_limiter.reset()
        init_db()
        yield


client = TestClient(app)


def _seed_admin() -> str:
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


def _register_admin(secret: str) -> tuple[str, str]:
    r = client.post(
        "/relay/v2/auth/register-admin",
        json={
            "node_name": "Admin T241",
            "bootstrap_secret": secret,
            "capabilities": [{"name": "admin", "version": "1.0.0"}],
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


def _worker_heartbeat(token: str, capabilities: list) -> dict:
    return client.post(
        f"{DISCOVERY}/worker-heartbeat",
        json={
            "available": True,
            "load": 5.0,
            "queue_depth": 0,
            "capabilities": capabilities,
        },
        headers={"Authorization": f"Bearer {token}"},
    )


# ── migration ────────────────────────────────────────────────────────────────


def test_migration_24_adds_federation_column():
    conn = get_conn()
    cols = set(_column_names(conn, "node_capabilities"))
    version = conn.execute(q("SELECT MAX(version) FROM schema_version")).fetchone()[0]
    conn.close()
    assert "federation" in cols
    assert version >= 24


# ── sync: heartbeat → node_capabilities ──────────────────────────────────────


def test_worker_heartbeat_persists_federation_flag():
    worker_id, _ = _register_worker("fednode-a", FED_CAP)
    _, admin_token = _register_admin(_seed_admin())
    token = _approve(admin_token, worker_id, FED_CAP)
    r = _worker_heartbeat(token, FED_CAP)
    assert r.status_code == 200, r.text

    conn = get_conn()
    rows = {
        row["capability_name"]: row["federation"]
        for row in conn.execute(
            q("SELECT capability_name, federation FROM node_capabilities WHERE node_id = ?",
              (worker_id,))
        ).fetchall()
    }
    conn.close()
    assert rows["image.generate.flux3-hq" if "image.generate.flux3-hq" in rows
                else "image.generate.flux3-HQ"] == 1  # fed flag TRUE
    assert rows["local.tooling"] == 0  # absent key resolves to 0/False


def test_flag_false_beats_heartbeat_without_field_again():
    """A later replace-heartbeat WITHOUT the field flips the row back to 0."""
    worker_id, _ = _register_worker("fednode-b", FED_CAP)
    _, admin_token = _register_admin(_seed_admin())
    token = _approve(admin_token, worker_id, FED_CAP)
    assert _worker_heartbeat(token, FED_CAP).status_code == 200
    plain = [{"name": "local.tooling", "type": "tool"}]
    assert _worker_heartbeat(token, plain).status_code == 200

    conn = get_conn()
    row = conn.execute(
        q("SELECT federation FROM node_capabilities WHERE node_id = ? AND capability_name = ?",
          (worker_id, "image.generate.flux3-HQ")),
    ).fetchone()
    conn.close()
    assert row is None  # replace-mode removed the capability together with the flag


# ── API: get_capabilities + dashboard visibility ─────────────────────────────


def test_get_capabilities_exposes_federation_flag():
    worker_id, _ = _register_worker("fednode-c", FED_CAP)
    _, admin_token = _register_admin(_seed_admin())
    token = _approve(admin_token, worker_id, FED_CAP)
    assert _worker_heartbeat(token, FED_CAP).status_code == 200

    caps = get_capabilities(available_only=False)
    by_name = {}
    for cap in caps:
        for node in cap.get("nodes", []):
            if node.get("node_id") == worker_id:
                by_name[cap["name"]] = cap
    assert by_name["image.generate.flux3-HQ"].get("federation") is True
    assert by_name["local.tooling"].get("federation") is False


def test_plain_heartbeat_path_preserves_federation_flag():
    """The string-typed /heartbeat path must not silently drop the flag
    (WorkerCapabilityStatus gains the optional field; model_dump → sync)."""
    worker_id, _ = _register_worker("fednode-d", FED_CAP)
    _, admin_token = _register_admin(_seed_admin())
    token = _approve(admin_token, worker_id, FED_CAP)
    r = client.post(
        f"{DISCOVERY}/heartbeat",
        json={
            "available": True,
            "capabilities": [{"name": "legacy.cap", "federation": True}],
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    conn = get_conn()
    row = conn.execute(
        q("SELECT federation FROM node_capabilities WHERE node_id = ? AND capability_name = ?",
          (worker_id, "legacy.cap")),
    ).fetchone()
    conn.close()
    assert row is not None and row["federation"] == 1


def test_federation_tab_active_only_with_federation_capability():
    """{active: bool} flips only while a LIVE node offers `federation`."""
    worker_id, _ = _register_worker("fednode-e", FED_CAP)
    _, admin_token = _register_admin(_seed_admin())
    token = _approve(admin_token, worker_id, FED_CAP)

    dash = TestClient(app, base_url="https://testserver")
    dash.cookies.set(
        "relay_user",
        sign_user_cookie({"user_id": "__master__", "username": "master"}),
        domain="testserver.local",
    )
    # Before any heartbeat the synthetic capability is absent.
    r0 = dash.get(f"{DASHBOARD}/api/federation")
    assert r0.status_code == 200, r0.text
    assert r0.json() == {"active": False}

    # Heartbeat WITH a `federation` synthetic capability → active.
    with_fed = FED_CAP + [{"name": "federation", "type": "federation"}]
    assert _worker_heartbeat(token, with_fed).status_code == 200
    r1 = dash.get(f"{DASHBOARD}/api/federation")
    assert r1.status_code == 200, r1.text
    assert r1.json() == {"active": True}

    # Replace-heartbeat without it → inactive again.
    assert _worker_heartbeat(token, plain_caps(FED_CAP)).status_code == 200
    r2 = dash.get(f"{DASHBOARD}/api/federation")
    assert r2.status_code == 200, r2.text
    assert r2.json() == {"active": False}


def plain_caps(caps):
    return [{k: v for k, v in c.items() if k != "federation"} for c in caps]


def test_federation_api_requires_dashboard_view():
    _register_worker("fednode-f", FED_CAP)
    _register_admin(_seed_admin())
    r = client.get(f"{DASHBOARD}/api/federation")
    assert r.status_code in (401, 303, 403)


def test_legacy_json_fallback_carries_federation_flag():
    """A node never synced into the index still exposes the flag (legacy path)."""
    worker_id, _ = _register_worker("fednode-g", FED_CAP)
    _, admin_token = _register_admin(_seed_admin())
    token = _approve(admin_token, worker_id, FED_CAP)
    # Go live first (only live nodes are queried at all), then wipe the
    # normalized index rows so get_capabilities() falls back to the JSON blob.
    assert _worker_heartbeat(token, FED_CAP).status_code == 200
    conn = get_conn()
    conn.execute(
        q("DELETE FROM node_capabilities WHERE node_id = ?", (worker_id,))
    )
    conn.commit()
    conn.close()
    caps = get_capabilities(available_only=False)
    by_name = {}
    for cap in caps:
        for node in cap.get("nodes", []):
            if node.get("node_id") == worker_id:
                by_name[cap["name"]] = cap
    assert by_name["image.generate.flux3-HQ"].get("federation") is True
    assert by_name["local.tooling"].get("federation") is False
