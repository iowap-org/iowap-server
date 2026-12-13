"""T-243: federation limits — the two capability-description fields.

Model (Ronny 2026-10-22, carried through DEC 2026-12-12): the limits and
the target cluster are 2 FIELDS of the capability description the FedNode
provides and heartbeats — NO separate fed_grants-datenmodell with its own
key, and the SUBSCRIBING cluster server stores them not at all (a second
stale copy would be a drift source with zero use).

Server side (this file):
- `replace_fed_exposures`: forward_slots-precedent replace-mode — the
  heartbeat capabilities list is parsed in memory two-phase (a rejected
  declaration leaves the previous rows intact) and written as
  `fed_exposures` rows (migration 25). The heartbeat itself stays 200 via
  core/discovery.py swallow-and-log (presence is its main job).
- Heartbeat RESPONSE echoes the limits the FedNode must enforce + a
  deterministic version/hash of the limit set (sha256 over the canonical
  JSON) so the receiver can detect limit drift (T-120; T-243 (d)).
- DEC 2026-12-12: limits are DISPLAY-ONLY in the Federation section — no
  admin PUT fights the heartbeat (drift risk); node.yaml is the source.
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
from relay_server.core.federation import (
    FedExposureInvalid,
    fed_limit_set_for_node,
    list_fed_exposures,
    replace_fed_exposures,
)
from relay_server.main import app

DISCOVERY = "/relay/v2/discovery"

FED_CAPS = [
    {
        "name": "image.generate.flux3-HQ",
        "type": "ai",
        "federation": True,
        "fed_limits": {"max_rate_per_min": 2, "max_daily": 100, "max_parallel": 1},
        "fed_target_cluster": "CLUSTERB12",
    },
    {
        "name": "text.ollama.basic",
        "type": "ai",
        "federation": True,
        "fed_limits": {"max_daily": 10},
        "fed_target_cluster": "CLUSTERB12",
    },
    {"name": "plain.worker", "type": "tool"},  # no fed fields → no exposure row
]


@pytest.fixture(autouse=True)
def fresh_db():
    with tempfile.TemporaryDirectory() as tmp:
        settings.db_path = Path(tmp) / "t243_limits.db"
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


def _fed_harness(capabilities: list = FED_CAPS) -> tuple[str, str]:
    worker_id, _ = client.post(
        "/relay/v2/auth/register",
        json={
            "node_name": "fednode-limits",
            "endpoint": "http://localhost:9001",
            "capabilities": capabilities,
            "role": "service",
        },
    ).json()["node_id"], None
    r = client.post(
        "/relay/v2/auth/register-admin",
        json={
            "node_name": "Admin T243",
            "bootstrap_secret": _seed_admin(),
            "capabilities": [{"name": "admin", "version": "1.0.0"}],
        },
    )
    admin_token = r.json()["token"]
    token = client.post(
        f"/relay/v2/admin/nodes/{worker_id}/approve",
        json={"role": "service", "capabilities": capabilities},
        headers={"Authorization": f"Bearer {admin_token}"},
    ).json()["token"]
    return worker_id, token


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


def test_migration_25_creates_fed_exposures():
    conn = get_conn()
    tables = {r[0] for r in conn.execute(
        q("SELECT name FROM sqlite_master WHERE type='table'")
    ).fetchall()}
    conncols = [r[1] for r in conn.execute(
        q("PRAGMA table_info(fed_exposures)")
    ).fetchall()]
    version = conn.execute(q("SELECT MAX(version) FROM schema_version")).fetchone()[0]
    conn.close()
    assert "fed_exposures" in tables
    assert conncols[:4] == ["node_id", "capability_name", "fed_target_cluster", "limits"]
    assert version >= 25


def test_units_replace_fed_exposures_replace_mode():
    worker_id, _ = _fed_harness()
    # 1) two fed capabilities → two rows
    n = replace_fed_exposures(worker_id, FED_CAPS)
    assert n == 2
    rows = list_fed_exposures(node_id=worker_id)
    assert {(r["capability_name"], r["fed_target_cluster"]) for r in rows} == {
        ("image.generate.flux3-HQ", "CLUSTERB12"),
        ("text.ollama.basic", "CLUSTERB12"),
    }
    by_cap = {r["capability_name"]: r for r in rows}
    assert by_cap["image.generate.flux3-HQ"]["limits"] == {
        "max_rate_per_min": 2, "max_daily": 100, "max_parallel": 1,
    }
    assert by_cap["text.ollama.basic"]["limits"] == {"max_daily": 10}

    # 2) NEXT heartbeat replaces: one capability re-targeted, one gone
    n2 = replace_fed_exposures(
        worker_id,
        [{"name": "text.ollama.basic", "fed_limits": {"max_daily": 20},
          "fed_target_cluster": "CLUSTERX9"}],
    )
    assert n2 == 1
    rows2 = list_fed_exposures(node_id=worker_id)
    assert [(r["capability_name"], r["fed_target_cluster"], r["limits"])
            for r in rows2] == [("text.ollama.basic", "CLUSTERX9", {"max_daily": 20})]

    # 3) empty declaration → clears the node's rows (explicit clear, T-240-lesson)
    assert replace_fed_exposures(worker_id, []) == 0
    assert list_fed_exposures(node_id=worker_id) == []


def test_units_replace_fed_exposures_two_phase_keeps_previous_rows():
    """A rejected declaration must never touch the existing rows (Phase A)."""
    worker_id, _ = _fed_harness()
    assert replace_fed_exposures(worker_id, FED_CAPS) == 2
    bad = FED_CAPS + [{"name": "ok.cap", "fed_limits": {"max_daily": 0}, "fed_target_cluster": "C"}]  # < 1
    with pytest.raises(FedExposureInvalid) as exc:
        replace_fed_exposures(worker_id, bad)
    assert "fed_limits.max_daily" in exc.value.message
    # previous rows intact
    assert len(list_fed_exposures(node_id=worker_id)) == 2


@pytest.mark.parametrize(
    "entry,expect_reject",
    [
        ({"name": "x.cap", "fed_target_cluster": "C"}, "fed_target without fed_limits"),
        ({"name": "x.cap", "fed_limits": {"max_daily": 5}}, "fed_limits without fed_target_cluster"),
        ({"name": "x.cap", "fed_limits": "no", "fed_target_cluster": "C"}, "non-dict limits"),
        ({"name": "x.cap", "fed_limits": {"unknown": 1}, "fed_target_cluster": "C"}, "foreign key"),
        ({"name": "x.cap", "fed_limits": {"max_daily": True}, "fed_target_cluster": "C"}, "bool int"),
        ({"name": "x.cap", "fed_limits": {"max_daily": 0}, "fed_target_cluster": "C"}, "below 1"),
        ({"name": "x.cap", "fed_limits": None, "fed_target_cluster": ""}, "empty target"),
        ({"name": "x.cap", "fed_limits": {"max_daily": 5}, "fed_target_cluster": 12}, "target type"),
    ],
)
def test_units_replace_fed_exposures_loud_validation(entry, expect_reject):
    worker_id, _ = _fed_harness()
    with pytest.raises(FedExposureInvalid):
        replace_fed_exposures(worker_id, [entry])


@pytest.mark.parametrize(
    "entry",
    [
        "plain-string-capability",              # T-026 string caps are legal → skip
        {"name": "", "fed_limits": {"max_daily": 5}, "fed_target_cluster": "C"},  # nameless → skip
        {"name": "plain.cap", "type": "tool"},  # no fed fields at all → not an exposure
        {"name": "x.cap", "fed_limits": {}, "fed_target_cluster": "C"},  # both keys, empty limits → OK
    ],
)
def test_units_replace_fed_exposures_skips_non_exposure_entries(entry):
    worker_id, _ = _fed_harness()
    count = replace_fed_exposures(worker_id, [entry])
    if isinstance(entry, dict) and entry.get("name") == "x.cap":
        assert count == 1
    else:
        assert count == 0


def test_units_fed_limit_set_hash_deterministic_and_drifting():
    worker_id, _ = _fed_harness()
    assert replace_fed_exposures(worker_id, FED_CAPS) == 2
    set1 = fed_limit_set_for_node(worker_id)
    assert set1 is not None and set1["exposures"] == [
        {
            "capability": "image.generate.flux3-HQ",
            "fed_target_cluster": "CLUSTERB12",
            "limits": {"max_rate_per_min": 2, "max_daily": 100, "max_parallel": 1},
        },
        {
            "capability": "text.ollama.basic",
            "fed_target_cluster": "CLUSTERB12",
            "limits": {"max_daily": 10},
        },
    ]
    assert set1["set_hash"].startswith("sha256:")
    # deterministic within the same limit set …
    assert fed_limit_set_for_node(worker_id) == set1
    # … and changes when a limit changes (drift detection, T-120)
    replace_fed_exposures(
        worker_id,
        [{"name": "text.ollama.basic", "fed_limits": {"max_daily": 11},
          "fed_target_cluster": "CLUSTERB12"}],
    )
    set2 = fed_limit_set_for_node(worker_id)
    assert set2["set_hash"] != set1["set_hash"]
    # a node WITHOUT exposures has no limit set
    plain_caps = [{"name": "plain.worker", "type": "tool"}]
    plain_replace = replace_fed_exposures(worker_id, plain_caps)
    assert plain_replace == 0
    assert fed_limit_set_for_node(worker_id) is None


# ── heartbeat channel + response ─────────────────────────────────────────────


def test_heartbeat_derives_exposures_from_capabilities():
    worker_id, token = _fed_harness()
    r = _worker_heartbeat(token, FED_CAPS)
    assert r.status_code == 200, r.text
    rows = list_fed_exposures(node_id=worker_id)
    assert len(rows) == 2

    # replace-capabilities on the next beat re-derive the rows
    r2 = _worker_heartbeat(
        token,
        [
            {"name": "text.ollama.basic", "federation": True,
             "fed_limits": {"max_rate_per_min": 7}, "fed_target_cluster": "CLUSTERB12"},
            {"name": "plain.worker", "type": "tool"},
        ],
    )
    assert r2.status_code == 200, r2.text
    rows2 = list_fed_exposures(node_id=worker_id)
    assert [(r["capability_name"], r["fed_target_cluster"], r["limits"]) for r in rows2] == [
        ("text.ollama.basic", "CLUSTERB12", {"max_rate_per_min": 7})
    ]


def test_heartbeat_response_echoes_limits_with_hash():
    _, token = _fed_harness()
    r = _worker_heartbeat(token, FED_CAPS)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    limits = body["fed_limits"]
    assert limits["set_hash"].startswith("sha256:")
    assert len(limits["exposures"]) == 2

    # a plain worker with no fed fields gets NO fed_limits echo
    r_plain = _worker_heartbeat(token, [{"name": "plain.worker", "type": "tool"}])
    assert r_plain.status_code == 200
    assert "fed_limits" not in r_plain.json()


def test_heartbeat_with_malformed_limits_keeps_200_and_rows():
    """Loud declaration failure: heartbeat stays 200, stale rows intact,
    reason in the log (forward_slots precedent)."""
    worker_id, token = _fed_harness()
    assert _worker_heartbeat(token, FED_CAPS).status_code == 200
    bad = [{"name": "image.generate.flux3-HQ", "federation": True,
            "fed_limits": {"max_daily": 0}, "fed_target_cluster": "CLUSTERB12"}]
    r = _worker_heartbeat(token, bad)
    assert r.status_code == 200, r.text
    # previous exposure rows NOT touched by the rejected declaration
    rows = list_fed_exposures(node_id=worker_id)
    assert len(rows) == 2


def test_unknown_node_is_loud():
    # A node that is not registered has no FK target — loud in Phase B
    # (after a clean Phase A); the caller sees the exact reason.
    with pytest.raises(FedExposureInvalid, match="not registered"):
        replace_fed_exposures("NOSUCHNODE", [])
