"""T-242: the Federation section in the dashboard.

Layout (Ronny 2026-10-22): the overview like the node one — only instead of
nodes the EXTERNAL CLUSTERS with their release capabilities; clicking a
cluster opens the capability overview, per capability then
Subscribe/Unsubscribe buttons. DEC 2026-12-12 adds the pairing lifecycle:
Hello (transport × partner) → Approve-Card (pending/approved/attached/denied)
in the Node-Auto-Anmeldung pattern; capability display namespaced
`federation:<cluster_id>:<capability>` + badge + route chips
(free channels only, display-only).

Server pieces of this commit:
- GET /relay/v2/dashboard/api/federation → {"active": bool} (tab visibility,
  landed with T-241).
- GET /api/federation/clusters → grid payload + pending pairing cards.
- GET /api/federation/cluster/{cluster_id} → drill-down payload (capabilities
  namespaced + subscribed flag; Releases/Freigaben = the exposures declared
  FOR this cluster incl. limits + hash).
- POST /api/federation/cluster/{cluster_id}/pairing → Approve/Deny flips the
  ADMIN state (fed_pairings) — the server flips only the admin status, keys
  stay FedNode-side; the return path of a release is the heartbeat response
  (pairing_decisions[] echo per pending mirror entry, T-113 contract).
- POST /api/federation/cluster/{cluster_id}/subscribe | /unsubscribe →
  fed_subscriptions (who subscribes to what).
- GET /relay/v2/dashboard/federation/cluster/{cluster_id} → static/
  cluster-profile.html (the nodePageOverlay iframe target).

The cluster mirror (fed_external_clusters) is fed by the heartbeat field
`fed_external[]` — T-244 lands the wire field; here the fixtures drive
core/federation.replace_fed_external directly.
"""

import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import os

os.environ["RELAY_DB_PATH"] = ""

from relay_server.api.v2.auth import limiter as auth_limiter
from relay_server.config import settings
from relay_server.core.auth import generate_secret, hash_secret
from relay_server.core.db import get_conn, init_db, q
from relay_server.core.federation import (
    pairing_decisions_reply,
    replace_fed_external,
    upsert_pairing_decision,
)
from relay_server.core.session import generate_csrf_token, sign_user_cookie
from relay_server.main import app

DASHBOARD = "/relay/v2/dashboard"

MIRROR_ENTRY = {
    "cluster_id": "CLUSTERB12",
    "label": "Cluster B — GPU fleet",
    "capabilities": [
        {"cluster_id": "CLUSTERB12", "capability": "image.generate.flux3-HQ",
         "offer": {"max_daily": 100}, "updated_at": "2026-12-12T10:00:00+00:00"},
        {"cluster_id": "CLUSTERB12", "capability": "text.translate.de.en",
         "offer": None, "updated_at": "2026-12-12T10:00:00+00:00"},
    ],
    "pairing": {
        "transport": "relay",
        "fingerprint": "FP-B12-AAAA",
        "route": "/fed/v1/external",
        "state": "pending",
        "requested_at": "2026-12-12T09:00:00+00:00",
    },
}


@pytest.fixture(autouse=True)
def fresh_db():
    with tempfile.TemporaryDirectory() as tmp:
        settings.db_path = Path(tmp) / "t242_dashboard.db"
        settings.heartbeat_interval_seconds = 10
        settings.heartbeat_timeout_multiplier = 5
        settings.session_cookie_secure = False
        auth_limiter.reset()
        init_db()
        yield


client = TestClient(app)
dash = TestClient(app, base_url="https://testserver")


def _master_session() -> None:
    dash.cookies.set(
        "relay_user",
        sign_user_cookie({"user_id": "__master__", "username": "master"}),
        domain="testserver.local",
    )


def _csrf_headers() -> dict:
    """Double-submit pattern (tests/test_t280_task_submit_create_gate.py)."""
    token = generate_csrf_token()
    dash.cookies.set("relay_csrf", token, domain="testserver.local")
    return {"X-CSRF-Token": token}


def _seed_admin() -> str:
    secret = generate_secret("adm_")
    conn = get_conn()
    conn.execute(
        q("INSERT INTO admin_seeds (seed_id, seed_hash, role, created_at)"
          " VALUES (?, ?, ?, ?)",
          ("master", hash_secret(secret), "admin", "2026-01-01T00:00:00+00:00"))
    )
    conn.commit()
    conn.close()
    return secret


def _seed_fed_node() -> tuple[str, str]:
    """Register + approve + heartbeat a FedNode advertising `federation`."""
    secret = _seed_admin()
    r = client.post(
        "/relay/v2/auth/register",
        json={
            "node_name": "fednode-dash",
            "endpoint": "http://localhost:9001",
            "capabilities": [{"name": "federation", "type": "federation"}],
            "role": "service",
        },
    )
    assert r.status_code == 200, r.text
    worker_id = r.json()["node_id"]
    r = client.post(
        "/relay/v2/auth/register-admin",
        json={
            "node_name": "Admin T242",
            "bootstrap_secret": secret,
            "capabilities": [{"name": "admin", "version": "1.0.0"}],
        },
    )
    assert r.status_code == 200, r.text
    admin_token = r.json()["token"]
    r = client.post(
        f"/relay/v2/admin/nodes/{worker_id}/approve",
        json={"role": "service",
              "capabilities": [{"name": "federation", "type": "federation"}]},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    hb = client.post(
        "/relay/v2/discovery/worker-heartbeat",
        json={"available": True, "load": 1.0, "queue_depth": 0,
              "capabilities": [{"name": "federation", "type": "federation"}]},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert hb.status_code == 200, hb.text
    return worker_id, token


# ── auth gates ───────────────────────────────────────────────────────────────


def test_federation_endpoints_require_session():
    _seed_fed_node()
    for path, method in [
        ("/api/federation", "get"),
        ("/api/federation/clusters", "get"),
        ("/api/federation/cluster/CLUSTERB12", "get"),
        ("/api/federation/cluster/CLUSTERB12/subscribe", "post"),
    ]:
        r = getattr(dash, method)(f"{DASHBOARD}{path}")
        assert r.status_code in (401, 303, 403), (path, r.status_code)


# ── tab flag + grid ──────────────────────────────────────────────────────────


def test_tab_flag_active_mirror_grid():
    worker_id, _token = _seed_fed_node()

    # With a fed node but no mirrored clusters: active, no clusters yet.
    _master_session()
    assert dash.get(f"{DASHBOARD}/api/federation").json() == {"active": True}
    grid = dash.get(f"{DASHBOARD}/api/federation/clusters").json()
    assert grid == {"clusters": [], "pairings_pending": []}

    # The FedNode mirrors one external cluster incl. pending pairing.
    assert replace_fed_external(worker_id, [MIRROR_ENTRY]) == 1
    grid = dash.get(f"{DASHBOARD}/api/federation/clusters").json()
    assert len(grid["clusters"]) == 1
    cluster = grid["clusters"][0]
    assert cluster["cluster_id"] == "CLUSTERB12"
    assert cluster["label"] == "Cluster B — GPU fleet"
    assert cluster["pairing"]["state"] == "pending"
    assert cluster["node_id"] == worker_id
    assert len(cluster["capabilities"]) == 2
    assert cluster["capability_count"] == 2

    # The pending pairing appears as an Approve-Card (Node-Auto-Anmeldung).
    pending = grid["pairings_pending"]
    assert len(pending) == 1
    card = pending[0]
    assert card["cluster_id"] == "CLUSTERB12"
    assert card["fingerprint"] == "FP-B12-AAAA"
    assert card["state"] == "pending"
    assert card["transport"] == "relay"
    assert card["route"] == "/fed/v1/external"


def test_pairing_admin_decision_survives_mirror_replace():
    """fed_pairings is RELAY-owned: the next heartbeat (mirror replace) must
    not wipe the admin decision; the pending card disappears once the node
    re-mirrors the decided state (badge stays visible via pairing_view)."""
    worker_id, _token = _seed_fed_node()
    replace_fed_external(worker_id, [MIRROR_ENTRY])

    r = dash.post(
        f"{DASHBOARD}/api/federation/cluster/CLUSTERB12/pairing",
        json={"fingerprint": "FP-B12-AAAA", "decision": "approved", "transport": "relay"},
        headers=_csrf_headers(),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"cluster_id": "CLUSTERB12", "state": "approved"}

    # Simulate the node re-mirroring the SAME pending state (it has not seen
    # the decision yet): the admin decision survives.
    replace_fed_external(worker_id, [MIRROR_ENTRY])
    conn = get_conn()
    row = conn.execute(
        q("SELECT state FROM fed_pairings WHERE cluster_id = ?", ("CLUSTERB12",))
    ).fetchone()
    conn.close()
    assert row["state"] == "approved"

    # … and because a decision now exists, the pair is NOT pending-on-board
    # anymore (the approve card is answered, only the badge remains).
    grid = dash.get(f"{DASHBOARD}/api/federation/clusters").json()
    assert grid["pairings_pending"] == []
    # the response echo carries the decision for the still-pending mirror
    decisions = pairing_decisions_reply(worker_id)
    assert decisions == [{
        "cluster_id": "CLUSTERB12",
        "fingerprint": "FP-B12-AAAA",
        "decision": "approved",
        "transport": "relay",
    }]

    # Node re-mirrors the decided state → the echo stops (nothing pending left).
    decided = dict(MIRROR_ENTRY, pairing=dict(MIRROR_ENTRY["pairing"], state="approved"))
    replace_fed_external(worker_id, [decided])
    assert pairing_decisions_reply(worker_id) == []


def test_pairing_decisions_echo_skips_undecided_entries():
    worker_id, _token = _seed_fed_node()
    replace_fed_external(worker_id, [MIRROR_ENTRY])
    # pending mirror without any admin decision → NO echo (nothing to tell)
    assert pairing_decisions_reply(worker_id) == []
    upsert_pairing_decision("CLUSTERB12", "FP-B12-AAAA", "denied")
    decisions = pairing_decisions_reply(worker_id)
    assert decisions[0]["decision"] == "denied"


def test_pairing_action_validation():
    _seed_fed_node()
    _master_session()
    headers = _csrf_headers()
    r = dash.post(
        f"{DASHBOARD}/api/federation/cluster/NOSUCH/pairing",
        json={"fingerprint": "FP-X", "decision": "approved"},
        headers=headers,
    )
    assert r.status_code == 404
    r = dash.post(
        f"{DASHBOARD}/api/federation/cluster/CLUSTERB12/pairing",
        json={"fingerprint": "FP-B12-AAAA", "decision": "maybe"},
        headers=headers,
    )
    assert r.status_code == 422
    # spoof-alarm shape: a DIFFERENT fingerprint for the same cluster is a
    # separate pairing row (same cluster identity ≠ same partner) — loud
    # detection is the Approve-Card's comparison view; both stay visible.
    r = dash.post(
        f"{DASHBOARD}/api/federation/cluster/NOSUCH/pairing",
        json={"fingerprint": "FP-X", "decision": "denied"},
        headers=headers,
    )
    assert r.status_code == 404


# ── subscriptions ────────────────────────────────────────────────────────────


def test_subscribe_unsubscribe_writes_fed_subscriptions():
    worker_id, _token = _seed_fed_node()
    replace_fed_external(worker_id, [MIRROR_ENTRY])
    _master_session()
    headers = _csrf_headers()

    r = dash.post(
        f"{DASHBOARD}/api/federation/cluster/CLUSTERB12/subscribe",
        json={"capability": "image.generate.flux3-HQ"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    conn = get_conn()
    rows = conn.execute(
        q("SELECT cluster_id, capability, node_id FROM fed_subscriptions")
    ).fetchall()
    conn.close()
    assert [(row["cluster_id"], row["capability"], row["node_id"]) for row in rows] == [
        ("CLUSTERB12", "image.generate.flux3-HQ", worker_id)
    ]

    # unknown capability in that cluster → loud
    r = dash.post(
        f"{DASHBOARD}/api/federation/cluster/CLUSTERB12/subscribe",
        json={"capability": "not.offered"},
        headers=headers,
    )
    assert r.status_code == 422
    # unknown cluster → 404
    r = dash.post(
        f"{DASHBOARD}/api/federation/cluster/NOSUCH/subscribe",
        json={"capability": "anything"},
        headers=headers,
    )
    assert r.status_code == 404

    # unsubscribe removes the row; unsubscribing an absent row is loud
    r = dash.post(
        f"{DASHBOARD}/api/federation/cluster/CLUSTERB12/unsubscribe",
        json={"capability": "image.generate.flux3-HQ"},
        headers=headers,
    )
    assert r.status_code == 200
    conn = get_conn()
    assert conn.execute(q("SELECT COUNT(*) FROM fed_subscriptions")).fetchone()[0] == 0
    conn.close()
    r = dash.post(
        f"{DASHBOARD}/api/federation/cluster/CLUSTERB12/unsubscribe",
        json={"capability": "image.generate.flux3-HQ"},
        headers=headers,
    )
    assert r.status_code == 404


# ── drill-down + page ────────────────────────────────────────────────────────


def test_cluster_profile_payload_namespaced_and_releases():
    worker_id, _token = _seed_fed_node()
    # exposures: the FedNode's release declaration FOR this cluster
    from relay_server.core.federation import replace_fed_exposures

    replace_fed_exposures(worker_id, [
        {"name": "image.generate.flux3-HQ", "federation": True,
         "fed_limits": {"max_daily": 100}, "fed_target_cluster": "CLUSTERB12"},
    ])
    replace_fed_external(worker_id, [MIRROR_ENTRY])
    _master_session()
    headers = _csrf_headers()
    dash.post(
        f"{DASHBOARD}/api/federation/cluster/CLUSTERB12/subscribe",
        json={"capability": "text.translate.de.en"},
        headers=headers,
    )

    r = dash.get(f"{DASHBOARD}/api/federation/cluster/CLUSTERB12")
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["cluster_id"] == "CLUSTERB12"
    assert payload["label"] == "Cluster B — GPU fleet"
    assert payload["federation_active"] is True
    # capabilities: namespaced display + badge + subscribed flag
    caps = {c["capability"]: c for c in payload["capabilities"]}
    assert caps["image.generate.flux3-HQ"]["display"] == (
        "federation:CLUSTERB12:image.generate.flux3-HQ"
    )
    assert caps["image.generate.flux3-HQ"]["subscribed"] is False
    assert caps["text.translate.de.en"]["subscribed"] is True
    # route chips (display-only, DEC): NUR freigeschaltete Kanäle — while the
    # pairing has no relay decision the chip list stays empty.
    assert payload["routes"] == []
    # approve the pairing → the channel is freigeschaltet → the chip appears
    r = dash.post(
        f"{DASHBOARD}/api/federation/cluster/CLUSTERB12/pairing",
        json={"fingerprint": "FP-B12-AAAA", "decision": "approved",
              "transport": "relay", "route": "/fed/v1/external"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    payload = dash.get(f"{DASHBOARD}/api/federation/cluster/CLUSTERB12").json()
    assert payload["routes"] == [
        {"route": "/fed/v1/external", "transport": "relay", "state": "approved"}
    ]
    # Releases/Freigaben: the exposures declared FOR this target cluster
    assert payload["releases"] == [{
        "capability": "image.generate.flux3-HQ",
        "fed_target_cluster": "CLUSTERB12",
        "limits": {"max_daily": 100},
        "set_hash": payload["releases"][0]["set_hash"],
    }]
    assert payload["releases"][0]["set_hash"].startswith("sha256:")
    # pairing view (mirror + admin)
    assert payload["pairing"]["state"] == "pending"
    assert payload["pairing"]["fingerprint"] == "FP-B12-AAAA"
    assert payload["pairing"]["admin_state"] == "approved"

    # unknown cluster → 404
    r = dash.get(f"{DASHBOARD}/api/federation/cluster/NOSUCH")
    assert r.status_code == 404


def test_cluster_profile_page_served_and_unknown_404():
    worker_id, _token = _seed_fed_node()
    replace_fed_external(worker_id, [MIRROR_ENTRY])
    _master_session()
    r = dash.get(f"{DASHBOARD}/federation/cluster/CLUSTERB12")
    assert r.status_code == 200, r.text
    assert "Cluster" in r.text or "cluster" in r.text
    # the iframe overlay loads the SAME URL the JS opens
    r = dash.get(f"{DASHBOARD}/federation/cluster/NOSUCH")
    assert r.status_code == 404
