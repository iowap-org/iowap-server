"""T-268: the stage fail path — POST /relay/v2/scheduler/stages/{stage_id}/fail.

Befund (externe Review, code-verifiziert): Handler-Fehler erreichten Status
``failed`` NIE — beide Node-Daemons liefern Fehler über den **complete**-Endpoint
als ``status='completed'`` ab; ``core/scheduler.py`` ``complete_stage`` prüft
``result["error"]`` nie; die Scheduler-API hatte keinen Fail/Release-Endpoint.
Der einzige Pfad zu ``failed`` war der Claim-TTL-Watchdog
``release_or_fail_claims`` (Retry-Budget), obwohl die Doku (node/handlers/
contract.md, "Two failure paths") in-band UND out-of-band versprach.

Ronny-Entscheidung 2026-12-02 (DECISIONS.md, verbindlich):
* in-band (Handler lief komplett, Exit 0; conforming Envelope) → Terminal-Fail
  OHNE automatischen Re-Run (Side-Effect-Argument: HA-Aktuatorik/Paperless —
  Re-Run = doppelt feuern) → ``retryable=False``.
* out-of-band (Non-zero Exit / Timeout / Kill / Output-Cap) → Retry-Budget:
  ``retry_count+1``; unter Budget Release auf ``pending`` (irgendein Node darf
 再度 claimen), über Budget ``failed`` inkl. Task-Fail-Propagation
  → ``retryable=True``.
* Der Klassifikator sitzt beim Node (``_handler.origin``: in_band/out_of_band,
  exit-code-basiert); der Server TRUSTED das Flag und bleibt clueless — keine
  error-Text-Interpretation, keine serverseitige Retry-Entscheidung außer dem
  Flag.

Endpoint-/Body-Form (mit iowap-node Seite synchron, parallel implementierend):
``POST /relay/v2/scheduler/stages/{stage_id}/fail`` mit
``{"error": str (required), "retryable": bool = False, "result": dict | None = None}``.
Auth/404-Semantik spiegeln ``scheduler_complete_stage``; T-257-Muster: der
UPDATE trägt sein eigenes Status-Prädikat (rowcount 0 → None → 404 Shape).

Fixture-Muster folgt tests/test_owner_node_404.py (Pitfall 96: (a) register-admin
mit dem GESPEICHERTEN Seed-Secret, (b) Approve stellt NEUEN Runtime-Token aus —
der Rückgabewert ist der Worker-Token). Event-Prüfung über ``event_bus.recent``
(Muster test_forward_routing / test_artifact_observability).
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
from relay_server.main import app

BASE = "/relay/v2/scheduler"
CAP = "fail268.cap"


@pytest.fixture(autouse=True)
def fresh_db():
    """Use a temporary database per test and reset the event-bus history."""
    with tempfile.TemporaryDirectory() as tmp:
        settings.db_path = Path(tmp) / "t268.db"
        # Pin the defaults (Pitfall 96 / test_t229): shrinking heartbeat windows
        # make multi-step register/approve chains flaky.
        settings.heartbeat_interval_seconds = 10
        settings.heartbeat_timeout_multiplier = 5
        auth_limiter.reset()
        event_bus.clear()
        init_db()
        yield
        event_bus.clear()


client = TestClient(app)


def _events_of_type(etype: str) -> list:
    return [e for e in event_bus.recent(200) if e.get("type") == etype]


def _seed_admin() -> str:
    # register-admin accepts ONLY seed_id "master" (core/auth.py:277)
    secret = generate_secret("adm_")
    conn = get_conn()
    conn.execute(
        q(
            "INSERT INTO admin_seeds (seed_id, seed_hash, role, created_at) VALUES (?, ?, ?, ?)",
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
            "node_name": "Admin T268",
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
    # Pitfall 96 (b): approve EXCHANGES the register token for a NEW runtime
    # token — the return value is the token the worker uses from now on.
    r = client.post(
        f"/relay/v2/admin/nodes/{worker_id}/approve",
        json={"role": "service", "capabilities": caps},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _world() -> dict:
    """Approved admin + approved holder (holds CAP) + approved bystander."""
    _admin_id, admin_token = _register_admin(_seed_admin())
    holder_id, _pending = _register_worker("t268-holder", [{"name": CAP, "version": "1.0.0"}])
    holder_token = _approve(admin_token, holder_id, [{"name": CAP, "version": "1.0.0"}])
    other_id, _pending = _register_worker("t268-other", [{"name": "other.misc", "version": "1.0.0"}])
    other_token = _approve(admin_token, other_id, [{"name": "other.misc", "version": "1.0.0"}])
    return {"holder": holder_id, "holder_token": holder_token, "other": other_id, "other_token": other_token}


def _submit(token: str) -> str:
    r = client.post(
        BASE + "/tasks",
        json={
            "task_name": "t268",
            "stages": [
                {
                    "stage_name": "main",
                    "capability": CAP,
                    "depends_on": [],
                    "payload": {"k": "v"},
                }
            ],
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    return r.json()["task"]["task_id"]


def _claim(token: str) -> str | None:
    r = client.post(
        BASE + "/claim",
        json={"capability": CAP},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    stage = r.json().get("stage")
    return stage["stage_id"] if stage else None


def _fail(
    token: str,
    stage_id: str,
    error: str = "handler boom",
    retryable: bool | None = None,
    result: dict | None = None,
):
    body: dict = {"error": error}
    if retryable is not None:
        body["retryable"] = retryable
    if result is not None:
        body["result"] = result
    return client.post(
        f"{BASE}/stages/{stage_id}/fail",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    )


def _notes(task_id: str) -> list:
    conn = get_conn()
    try:
        return conn.execute(
            q("SELECT node_id, message, kind FROM task_notes WHERE task_id = ? ORDER BY id", (task_id,))
        ).fetchall()
    finally:
        conn.close()


def _stage_row(stage_id: str):
    conn = get_conn()
    try:
        return conn.execute(q("SELECT * FROM task_stages WHERE stage_id = ?", (stage_id,))).fetchone()
    finally:
        conn.close()


def _claimed_stage() -> tuple[dict, str, str]:
    """Submit + claim one single-stage task; return (world, task_id, stage_id)."""
    w = _world()
    task_id = _submit(w["holder_token"])
    stage_id = _claim(w["holder_token"])
    assert stage_id, "the single stage must be claimable by the holder"
    return w, task_id, stage_id


# ── in-band: terminal fail without re-run ──────────────────────────


def test_fail_in_band_terminal_fails_stage_and_persists_envelope():
    w, task_id, stage_id = _claimed_stage()
    envelope = {"status": "error", "error": "handler boom", "_handler": {"origin": "in_band"}}
    r = _fail(w["holder_token"], stage_id, retryable=False, result=envelope)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stage_id"] == stage_id
    assert body["status"] == "failed"
    assert body["released"] is False

    row = _stage_row(stage_id)
    assert row["status"] == "failed"
    assert row["claimed_by"] is None
    assert row["result"]  # envelope persisted verbatim for the task view
    import json

    assert json.loads(row["result"]) == envelope

    # in-band failed the task too (linear failure policy, T-189 F-05)
    assert body["task_status"] == "failed"


def test_fail_in_band_without_result_uses_fallback_envelope():
    w, task_id, stage_id = _claimed_stage()
    r = _fail(w["holder_token"], stage_id, error="handler boom", retryable=False)
    assert r.status_code == 200, r.text
    import json

    row = _stage_row(stage_id)
    assert json.loads(row["result"]) == {"status": "error", "error": "handler boom"}


def test_fail_in_band_last_open_stage_fails_task_with_events():
    w, task_id, stage_id = _claimed_stage()
    r = _fail(w["holder_token"], stage_id, retryable=False)
    assert r.status_code == 200, r.text

    failed = _events_of_type("stage_failed")
    assert len(failed) == 1, [
        (e.get("type"), e.get("payload")) for e in event_bus.recent(200)
    ]
    payload = failed[0]["payload"]
    assert payload["task_id"] == task_id
    assert payload["stage_id"] == stage_id
    assert payload["capability"] == CAP
    assert payload["error"] == "handler boom"
    assert payload["released"] is False

    task_failed = _events_of_type("task_failed")
    assert [e["payload"] for e in task_failed] == [{"task_id": task_id}]

    changes = _events_of_type("status_changed")
    # event_bus.recent() is newest-first and the claim itself already
    # publishes pending->claimed (existing behavior) — assert the fail
    # transition by exact payload membership, order-agnostic.
    stage_change = [
        e["payload"] for e in changes if e["payload"]["entity_type"] == "stage" and e["payload"]["entity_id"] == stage_id
    ]
    assert {
        "entity_type": "stage",
        "entity_id": stage_id,
        "old_status": "claimed",
        "new_status": "failed",
    } in stage_change
    task_change = [
        e["payload"] for e in changes if e["payload"]["entity_type"] == "task" and e["payload"]["entity_id"] == task_id
    ]
    assert task_change and "failed" in [c["new_status"] for c in task_change]


def test_fail_default_retryable_is_false():
    w, task_id, stage_id = _claimed_stage()
    # Body-Form contract: "retryable" absent → in-band → terminal fail.
    r = _fail(w["holder_token"], stage_id, error="handler boom")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "failed"
    assert r.json()["released"] is False


def test_fail_missing_error_field_is_422():
    w, task_id, stage_id = _claimed_stage()
    r = client.post(
        f"{BASE}/stages/{stage_id}/fail",
        json={"retryable": False},
        headers={"Authorization": f"Bearer {w['holder_token']}"},
    )
    assert r.status_code == 422, r.text


# ── out-of-band: retry budget (release → pending / over budget → failed) ──


def test_fail_out_of_band_releases_to_pending_with_note_and_reclaim():
    w, task_id, stage_id = _claimed_stage()
    r = _fail(w["holder_token"], stage_id, error="handler killed by timeout", retryable=True)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "pending"
    assert body["released"] is True
    assert body["retry_count"] == 1

    row = _stage_row(stage_id)
    assert row["status"] == "pending"
    assert row["claimed_by"] is None
    assert row["retry_count"] == 1
    assert row["result"] is None  # release persists NO result — the stage is open

    notes = _notes(task_id)
    assert len(notes) == 1
    assert notes[0]["node_id"] == w["holder"]
    assert notes[0]["message"] == f"stage attempt failed (retry 1/{settings.max_retries}): handler killed by timeout"

    # any node may claim the released stage again (holder re-claims here)
    assert _claim(w["holder_token"]) == stage_id


def test_fail_out_of_band_budget_exhaustion_fails_stage_and_task():
    w, task_id, stage_id = _claimed_stage()
    assert settings.max_retries == 2  # pinned default the decision assumes

    first = _fail(w["holder_token"], stage_id, retryable=True)
    assert first.status_code == 200 and first.json()["status"] == "pending"
    assert _claim(w["holder_token"]) == stage_id
    second = _fail(w["holder_token"], stage_id, retryable=True)
    assert second.status_code == 200 and second.json()["status"] == "pending"
    assert second.json()["retry_count"] == 2
    assert _claim(w["holder_token"]) == stage_id

    third = _fail(w["holder_token"], stage_id, error="still dying", retryable=True)
    assert third.status_code == 200, third.text
    body = third.json()
    assert body["status"] == "failed"
    assert body["released"] is False
    assert body["retry_count"] == 3
    assert body["task_status"] == "failed"

    row = _stage_row(stage_id)
    assert row["status"] == "failed"
    assert row["retry_count"] == 3
    assert _events_of_type("task_failed"), "budget exhaustion fails the task"


def test_fail_out_of_band_release_events():
    w, task_id, stage_id = _claimed_stage()
    r = _fail(w["holder_token"], stage_id, retryable=True)
    assert r.status_code == 200
    failed = _events_of_type("stage_failed")
    assert failed[0]["payload"]["released"] is True
    changes = _events_of_type("status_changed")
    # event_bus.recent() is newest-first and the claim itself already
    # publishes pending->claimed (existing behavior) — assert the release
    # transition by exact payload membership, order-agnostic.
    stage_change = [
        e["payload"] for e in changes if e["payload"]["entity_type"] == "stage" and e["payload"]["entity_id"] == stage_id
    ]
    assert {
        "entity_type": "stage",
        "entity_id": stage_id,
        "old_status": "claimed",
        "new_status": "pending",
    } in stage_change
    # a release is no failure — the task stays running
    assert _events_of_type("task_failed") == []


# ── admission: wrong node / unknown stage / orphaned ───────────────


def test_fail_wrong_node_returns_404_and_leaves_stage():
    w, task_id, stage_id = _claimed_stage()
    r = _fail(w["other_token"], stage_id)
    assert r.status_code == 404, r.text
    assert "Stage not found" in r.json()["detail"]
    row = _stage_row(stage_id)
    assert row["status"] == "claimed"
    assert row["claimed_by"] == w["holder"]
    assert _events_of_type("stage_failed") == []
    assert _events_of_type("task_failed") == []


def test_fail_unknown_stage_returns_404():
    w, task_id, stage_id = _claimed_stage()
    r = _fail(w["holder_token"], "stage_nope_f268")
    assert r.status_code == 404, r.text
    assert "Stage not found" in r.json()["detail"]
    assert _events_of_type("stage_failed") == []


def test_fail_orphaned_stage_is_allowed():
    w, task_id, stage_id = _claimed_stage()
    conn = get_conn()
    now = "2026-01-01T00:00:00+00:00"
    conn.execute(
        q("UPDATE task_stages SET status = 'orphaned', updated_at = ? WHERE stage_id = ?", (now, stage_id))
    )
    conn.commit()
    conn.close()

    r = _fail(w["holder_token"], stage_id, retryable=False)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "failed"
    assert body["task_status"] == "failed"

    changes = _events_of_type("status_changed")
    stage_change = [
        e["payload"] for e in changes if e["payload"]["entity_type"] == "stage" and e["payload"]["entity_id"] == stage_id
    ]
    assert {
        "entity_type": "stage",
        "entity_id": stage_id,
        "old_status": "orphaned",
        "new_status": "failed",
    } in stage_change


def test_fail_orphaned_stage_out_of_band_releases():
    w, task_id, stage_id = _claimed_stage()
    conn = get_conn()
    now = "2026-01-01T00:00:00+00:00"
    conn.execute(
        q("UPDATE task_stages SET status = 'orphaned', updated_at = ? WHERE stage_id = ?", (now, stage_id))
    )
    conn.commit()
    conn.close()

    r = _fail(w["holder_token"], stage_id, retryable=True)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "pending"
    assert body["released"] is True
    assert body["retry_count"] == 1
    notes = _notes(task_id)
    assert len(notes) == 1
