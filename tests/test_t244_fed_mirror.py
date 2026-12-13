"""T-244: the Rückkanal — mirror field, subscription pull, declared route.

Row T-244 (Roadmap server step 4, the REVERSE direction): the FedNode
heartbeats `fed_external[]` (cluster id, label, capabilities + pairing
status — the T-113 mirror contract), the server replaces its
`fed_external_clusters` rows per heartbeat; the server operator subscribes
in the dashboard (→ fed_subscriptions); the RÜCKKANAL queries the FedNode's
API / the relay answers. The server pushes NOTHING:
- the subscription pull is a node-token-authenticated GET on the relay —
  the relay ANSWERS with the subscriptions reachable through the asking
  FedNode (the consumer surface for W9/T-251);
- the FedNode-declared channel route (/fed/v1/external) rides the standard
  T-075 route registry (declared in the heartbeat → proxy answers requests
  to it under /api/node-routes/{node}/...).
"""

import json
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
from relay_server.main import app

DISCOVERY = "/relay/v2/discovery"
FED = "/relay/v2/federation"

MIRROR = [
    {
        "cluster_id": "CLUSTERB12",
        "label": "Cluster B",
        "capabilities": [
            {"cluster_id": "CLUSTERB12", "capability": "image.generate.flux3-HQ",
             "offer": None, "updated_at": "2026-12-12T10:00:00+00:00"},
        ],
        "pairing": {
            "transport": "relay",
            "fingerprint": "FP-B12",
            "route": "/fed/v1/external",
            "state": "pending",
            "requested_at": "2026-12-12T09:00:00+00:00",
        },
    },
    {
        "cluster_id": "CLUSTERC3",
        "label": "Cluster C (no pairing yet)",
        "capabilities": [],
    },
]


@pytest.fixture(autouse=True)
def fresh_db():
    with tempfile.TemporaryDirectory() as tmp:
        settings.db_path = Path(tmp) / "t244_mirror.db"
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
        q("INSERT INTO admin_seeds (seed_id, seed_hash, role, created_at)"
          " VALUES (?, ?, ?, ?)",
          ("master", hash_secret(secret), "admin", "2026-01-01T00:00:00+00:00"))
    )
    conn.commit()
    conn.close()
    return secret


def _harness() -> tuple[str, str]:
    secret = _seed_admin()
    r = client.post(
        "/relay/v2/auth/register",
        # non-loopback name: loopback endpoints are fail-closed NULLed by the
        # heartbeat (T-206) — which would also block the route's upstream.
        json={"node_name": "fednode-mirror", "endpoint": "http://fednode-mirror.test:9101",
              "capabilities": [
                  {"name": "federation", "type": "federation"},
                  {"name": "plain.worker", "type": "tool"},
              ],
              "role": "service"},
    )
    worker_id = r.json()["node_id"]
    admin_token = client.post(
        "/relay/v2/auth/register-admin",
        json={"node_name": "Admin T244", "bootstrap_secret": secret,
              "capabilities": [{"name": "admin", "version": "1.0.0"}]},
    ).json()["token"]
    token = client.post(
        f"/relay/v2/admin/nodes/{worker_id}/approve",
        json={"role": "service",
              "capabilities": [
                  {"name": "federation", "type": "federation"},
                  {"name": "plain.worker", "type": "tool"},
              ]},
        headers={"Authorization": f"Bearer {admin_token}"},
    ).json()["token"]
    return worker_id, token


def _heartbeat(token: str, extra: dict | None = None) -> dict:
    body = {
        "available": True,
        "load": 5.0,
        "queue_depth": 0,
        "capabilities": [{"name": "federation", "type": "federation"}],
        "routes": [{"path": "/fed/v1/external", "method": "GET",
                    "auth": "node_token", "upstream": "/fed/v1/external"}],
    }
    if extra:
        body.update(extra)
    return client.post(
        f"{DISCOVERY}/worker-heartbeat",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    )


def _mirror_rows(node_id: str) -> list[dict]:
    conn = get_conn()
    rows = [
        dict(r) for r in conn.execute(
            q("SELECT * FROM fed_external_clusters WHERE node_id = ?"
              " ORDER BY cluster_id", (node_id,)),
        ).fetchall()
    ]
    conn.close()
    for row in rows:
        row["capabilities"] = (
            json.loads(row["capabilities"]) if row["capabilities"] else []
        )
    return rows


def test_heartbeat_replaces_fed_external_mirror():
    worker_id, token = _harness()
    r = _heartbeat(token, {"fed_external": MIRROR})
    assert r.status_code == 200, r.text
    rows = _mirror_rows(worker_id)
    assert [(row["cluster_id"], row["label"]) for row in rows] == [
        ("CLUSTERB12", "Cluster B"),
        ("CLUSTERC3", "Cluster C (no pairing yet)"),
    ]
    b12 = rows[0]
    assert b12["pairing_transport"] == "relay"
    assert b12["pairing_fingerprint"] == "FP-B12"
    assert b12["pairing_route"] == "/fed/v1/external"
    assert b12["pairing_state"] == "pending"
    assert b12["pairing_requested_at"] == "2026-12-12T09:00:00+00:00"
    assert len(b12["capabilities"]) == 1
    # the capabilities mirror carries the node's verbatim W3 shapes, no
    # key material ever
    assert all(("fingerprint" not in json.dumps(item)) for item in b12["capabilities"])


def test_heartbeat_replacement_is_full_and_clearable():
    worker_id, token = _harness()
    assert _heartbeat(token, {"fed_external": MIRROR}).status_code == 200
    # next heartbeat WITHOUT the field → no change (forward_slots rule)
    assert _heartbeat(token).status_code == 200
    assert len(_mirror_rows(worker_id)) == 2
    # next heartbeat with an EMPTY list → explicit clear (T-240 lesson)
    assert _heartbeat(token, {"fed_external": []}).status_code == 200
    assert _mirror_rows(worker_id) == []
    # plain-string capabilities mirror entries stay allowed
    assert _heartbeat(token, {"fed_external": [
        {"cluster_id": "CLUSTERD4", "capabilities": ["tool.thing"]},
    ]}).status_code == 200
    rows = _mirror_rows(worker_id)
    assert rows[0]["cluster_id"] == "CLUSTERD4"
    assert rows[0]["capabilities"] == ["tool.thing"]


def test_heartbeat_with_malformed_mirror_keeps_200_and_rows():
    worker_id, token = _harness()
    assert _heartbeat(token, {"fed_external": MIRROR}).status_code == 200
    bad = [{"cluster_id": "X", "pairing": {"state": "sneaky"}}]  # invalid state
    r = _heartbeat(token, {"fed_external": bad})
    assert r.status_code == 200, r.text
    assert len(_mirror_rows(worker_id)) == 2  # previous rows intact


def test_pairing_decision_echo_rides_the_heartbeat_response():
    worker_id, token = _harness()
    assert _heartbeat(token, {"fed_external": MIRROR}).status_code == 200

    # pending mirror WITHOUT a relay decision → no echo yet
    body = _heartbeat(token).json()
    assert "pairing_decisions" not in body

    # the dashboard approve (relay-owned state — T-242 surface)
    dash = TestClient(app, base_url="https://testserver")
    from relay_server.core.session import generate_csrf_token, sign_user_cookie

    dash.cookies.set(
        "relay_user",
        sign_user_cookie({"user_id": "__master__", "username": "master"}),
        domain="testserver.local",
    )
    r = dash.post(
        "/relay/v2/dashboard/api/federation/cluster/CLUSTERB12/pairing",
        json={"fingerprint": "FP-B12", "decision": "approved", "transport": "relay",
              "route": "/fed/v1/external"},
        headers={"X-CSRF-Token": (lambda t: (
            dash.cookies.set("relay_csrf", t, domain="testserver.local"), t)[1])(
            generate_csrf_token()),
        },
    )
    assert r.status_code == 200, r.text

    # the NEXT heartbeat echoes the decision for the STILL-pending mirror
    body = _heartbeat(token).json()
    assert body["pairing_decisions"] == [
        {"cluster_id": "CLUSTERB12", "fingerprint": "FP-B12",
         "decision": "approved", "transport": "relay"}
    ]

    # the node re-mirrors the decided state → the echo stops
    decided = [dict(MIRROR[0], pairing=dict(MIRROR[0]["pairing"], state="approved")),
               MIRROR[1]]
    assert _heartbeat(token, {"fed_external": decided}).status_code == 200
    body = _heartbeat(token).json()
    assert "pairing_decisions" not in body


def test_subscription_pull_endpoint_answers_the_fednode():
    worker_id, token = _harness()
    assert _heartbeat(token, {"fed_external": MIRROR}).status_code == 200

    # no subscriptions yet
    r = client.get(f"{FED}/subscriptions", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    assert r.json() == {"subscriptions": [], "viewer": worker_id}

    # the operator subscribes (dashboard action, see T-242 surface)
    dash = TestClient(app, base_url="https://testserver")
    from relay_server.core.session import generate_csrf_token, sign_user_cookie

    dash.cookies.set(
        "relay_user",
        sign_user_cookie({"user_id": "__master__", "username": "master"}),
        domain="testserver.local",
    )
    t = generate_csrf_token()
    dash.cookies.set("relay_csrf", t, domain="testserver.local")
    r = dash.post(
        "/relay/v2/dashboard/api/federation/cluster/CLUSTERB12/subscribe",
        json={"capability": "image.generate.flux3-HQ"},
        headers={"X-CSRF-Token": t},
    )
    assert r.status_code == 200, r.text

    # the FedNode PULLS its subscriptions — the relay answers, pushes nothing
    r = client.get(f"{FED}/subscriptions", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    subs = r.json()["subscriptions"]
    assert [(s["cluster_id"], s["capability"], s["node_id"]) for s in subs] == [
        ("CLUSTERB12", "image.generate.flux3-HQ", worker_id)
    ]


def test_pull_endpoint_requires_node_token():
    r = client.get(f"{FED}/subscriptions")
    assert r.status_code in (401, 403)
    r = client.get(f"{FED}/subscriptions", headers={"Authorization": "Bearer garbage"})
    assert r.status_code in (401, 403)


def test_rueckkanal_route_declared_via_heartbeat_and_proxied():
    worker_id, token = _harness()
    r = _heartbeat(token)  # routes[] already included
    assert r.status_code == 200, r.text
    conn = get_conn()
    row = conn.execute(
        q("SELECT path, method, auth, upstream FROM node_routes WHERE node_id = ?",
          (worker_id,)),
    ).fetchone()
    conn.close()
    assert row is not None
    assert (row["path"], row["method"], row["auth"]) == (
        "/fed/v1/external", "GET", "node_token")

    # the declared Rückkanal route resolves through the T-075 proxy:
    # an anonymous caller is refused at the node_token auth gate…
    r_anon = client.get(
        f"/relay/v2/dashboard/api/node-routes/{worker_id}/fed/v1/external")
    assert r_anon.status_code in (401, 403)
    # …while an authenticated node token passes the gate, the lookup and the
    # T-206 target validation, then hits the (in-test unreachable) FedNode
    # upstream — the relay ANSWERS the Rückkanal-Anfrage with a loud 502
    # instead of ever pushing anything to the node.
    r_up = client.get(
        f"/relay/v2/dashboard/api/node-routes/{worker_id}/fed/v1/external",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r_up.status_code == 502, r_up.text
