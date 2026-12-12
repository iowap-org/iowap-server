"""T-277 (P1-02 / F-03): dashboard task-detail scoping — Option 1.

Before T-277 ``GET /relay/v2/dashboard/api/tasks/{task_id}`` returned the
full task detail to any session with only ``dashboard:view``: stages incl.
``payload`` and ``result`` (prompt/chat content) and the T-052 mini-chat
notes. Per the decision paper
(``iowap-server-dashboard-scope-design-2026-12-12.md``, Option 1):

- non-admin dashboard sessions additionally need ``tasks:view`` (403 else);
- non-admin sessions that are neither sender (``submitted_by``) nor owner
  (``owner_node_id``) of the task see METADATA only: stage ``payload`` /
  ``result`` nulled, ``notes`` emptied;
- the sender/owner keeps the full detail — human AuthContexts carry
  ``node_id == user_id`` (api/v2/security.py), so the check matches the
  T-227 sender semantics exactly;
- admin group users and the master seed session keep the full detail
  (check_dashboard_permission master/admin fallback, security.py);
- ``/api/overview`` stays deliberately metadata-for-all (F2) and carries
  no payload today — only the detail response is scoped here.
"""

import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

os.environ["RELAY_DB_PATH"] = ""

from relay_server.config import settings
from relay_server.core import users as users_core
from relay_server.core.db import get_conn, init_db, q
from relay_server.core.session import sign_user_cookie
from relay_server.main import app

BASE = "/relay/v2/dashboard"
NOW = "2026-12-12T00:00:00+00:00"
SECRET_PAYLOAD = {"prompt": "T277-SECRET-prompt"}
SECRET_RESULT = {"answer": "T277-SECRET-result"}
SECRET_NOTE = "T277-SECRET-note"


@pytest.fixture(autouse=True)
def fresh_db():
    """Temporary database per test (visibility-test pattern, T-193/T-248)."""
    with tempfile.TemporaryDirectory() as tmp:
        settings.db_path = Path(tmp) / "t277.db"
        settings.heartbeat_interval_seconds = 10
        settings.heartbeat_timeout_multiplier = 5
        init_db()
        yield


client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)


# ── helpers ──────────────────────────────────────────────────────────────


def _plant_session(user_id: str, username: str) -> None:
    # httpx stores cookies for single-label hosts under "<host>.local"
    # (T-193 lesson) — plant with that domain so request headers match.
    client.cookies.set(
        "relay_user",
        sign_user_cookie({"user_id": user_id, "username": username}),
        domain="testserver.local",
    )


def _make_user(username: str, groups: list) -> dict:
    return users_core.create_user(
        username,
        f"t277-{username}-Passphrase!",
        groups,
        force_password_change=False,
    )


def _seed_task(task_id: str, *, submitted_by: str, owner: str = "WORKER1") -> None:
    """One node-submitted task with sensitive stage payload/result + note.

    ``owner`` may be a real node id or a human user id — for the owner
    branch the caller seeds the node row with the user_id as node_id
    (human AuthContext semantics: node_id == user_id, security.py).
    """
    conn = get_conn()
    for node_id, name in (("SENDER1", "t277-sender-owner"), ("WORKER1", "t277-worker")):
        conn.execute(
            q(
                "INSERT OR IGNORE INTO nodes (node_id, node_name, status, capabilities,"
                " registered_at, last_seen) VALUES (?, ?, 'online', '[]', ?, ?)",
                (node_id, name, NOW, NOW),
            )
        )
    # Owner branch: a human-id owner resolves through a node row with
    # node_id == user_id (human AuthContext semantics, security.py).
    conn.execute(
        q(
            "INSERT OR IGNORE INTO nodes (node_id, node_name, status, capabilities,"
            " registered_at, last_seen) VALUES (?, ?, 'online', '[]', ?, ?)",
            (owner, f"t277-owner-{owner}", NOW, NOW),
        )
    )
    conn.execute(
        q(
            "INSERT INTO tasks (task_id, task_name, status, priority, owner_node_id,"
            " submitted_by, created_at, updated_at) VALUES (?, ?, 'completed', 5, ?, ?, ?, ?)",
            (task_id, f"t277-{task_id}", owner, submitted_by, NOW, NOW),
        )
    )
    conn.execute(
        q(
            "INSERT INTO task_stages (stage_id, task_id, stage_name, capability, status,"
            " sequence, timeout_seconds, payload, result, claimed_by, created_at, updated_at)"
            " VALUES (?, ?, 'main', 'chat.ai', 'completed', 0, 300, ?, ?, 'WORKER1', ?, ?)",
            (
                f"stage_{task_id}",
                task_id,
                '{"prompt": "T277-SECRET-prompt"}',
                '{"answer": "T277-SECRET-result"}',
                NOW,
                NOW,
            ),
        )
    )
    conn.execute(
        q(
            "INSERT INTO task_notes (task_id, node_id, message, created_at)"
            " VALUES (?, 'SENDER1', ?, ?)",
            (task_id, SECRET_NOTE, NOW),
        )
    )
    conn.commit()
    conn.close()


def _get_detail(task_id: str):
    r = client.get(f"{BASE}/api/tasks/{task_id}")
    return r


# ── T-277: redaction for non-admin, non-sender sessions ──────────────────


def test_viewer_sees_redacted_metadata_only():
    probe = _make_user("t277viewer", ["viewer"])
    _seed_task("task_T277V", submitted_by="SENDER1")
    _plant_session(probe["user_id"], "t277viewer")
    r = _get_detail("task_T277V")
    assert r.status_code == 200, r.text
    body = r.json()
    stage = body["stages"][0]
    assert stage["payload"] is None, "viewer must not see the stage payload"
    assert stage["result"] is None, "viewer must not see the stage result"
    assert body["notes"] == [], "viewer must not see the T-052 mini-chat notes"
    # Metadata (the F-03 monitoring surface) stays readable.
    assert body["task_id"] == "task_T277V"
    assert body["status"] == "completed"
    assert body["submitted_by"] == "SENDER1"
    assert stage["capability"] == "chat.ai"
    assert stage["status"] == "completed"


def test_user_role_sees_redacted_metadata_only():
    probe = _make_user("t277user", ["user"])
    _seed_task("task_T277U", submitted_by="SENDER1")
    _plant_session(probe["user_id"], "t277user")
    r = _get_detail("task_T277U")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stages"][0]["payload"] is None
    assert body["stages"][0]["result"] is None
    assert body["notes"] == []


# ── T-277: sender/owner keep the full detail (T-227 semantics) ───────────


def test_sender_keeps_own_payload():
    sender = _make_user("t277sender", ["user"])
    _seed_task("task_T277S", submitted_by=sender["user_id"])
    _plant_session(sender["user_id"], "t277sender")
    r = _get_detail("task_T277S")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stages"][0]["payload"] == SECRET_PAYLOAD
    assert body["stages"][0]["result"] == SECRET_RESULT
    assert [n["message"] for n in body["notes"]] == [SECRET_NOTE]


def test_owner_keeps_own_payload():
    # node_id == user_id for human AuthContexts, so an owner whose id is
    # the user id resolves through the same T-227 semantics.
    owner = _make_user("t277owner", ["user"])
    _seed_task("task_T277O", submitted_by="SENDER1", owner=owner["user_id"])
    _plant_session(owner["user_id"], "t277owner")
    r = _get_detail("task_T277O")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stages"][0]["payload"] == SECRET_PAYLOAD
    assert body["stages"][0]["result"] == SECRET_RESULT


# ── T-277: admin/master keep the full detail ─────────────────────────────


def test_admin_group_sees_full_detail():
    admin = _make_user("t277admin", ["admin"])
    _seed_task("task_T277A", submitted_by="SENDER1")
    _plant_session(admin["user_id"], "t277admin")
    r = _get_detail("task_T277A")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stages"][0]["payload"] == SECRET_PAYLOAD
    assert body["stages"][0]["result"] == SECRET_RESULT
    assert [n["message"] for n in body["notes"]] == [SECRET_NOTE]


def test_master_seed_session_sees_full_detail():
    _seed_task("task_T277M", submitted_by="SENDER1")
    _plant_session("__master__", "master")
    r = _get_detail("task_T277M")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stages"][0]["payload"] == SECRET_PAYLOAD
    assert body["stages"][0]["result"] == SECRET_RESULT
    assert [n["message"] for n in body["notes"]] == [SECRET_NOTE]


# ── T-277: tasks:view gate for non-admin detail access ───────────────────


def test_missing_tasks_view_returns_403():
    """A session without ``tasks:view`` gets 403 on the detail endpoint."""
    conn = get_conn()
    conn.execute(
        q(
            "INSERT INTO groups (group_id, group_name, description, created_at)"
            " VALUES ('grp_probe', 'probe', 't277 probe', ?)",
            (NOW,),
        )
    )
    conn.execute(
        q(
            "INSERT INTO group_permissions (group_id, permission_id, granted_at)"
            " VALUES ('grp_probe', 'perm_dashboard', ?)",
            (NOW,),
        )
    )
    conn.commit()
    conn.close()
    probe = _make_user("t277probe", ["probe"])
    _seed_task("task_T277P", submitted_by="SENDER1")
    _plant_session(probe["user_id"], "t277probe")
    assert _get_detail("task_T277P").status_code == 403
    # The gate fires before the lookup: unknown ids stay 403, never leak.
    assert _get_detail("task_T277P-nonexistent").status_code == 403
