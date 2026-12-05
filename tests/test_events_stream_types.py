"""T-272: SSE stream type filter must accept every type the bus publishes.

Bug: ``api/v2/events.py:KNOWN_EVENT_TYPES`` listed 8 types while the bus fires
13 client-subscribable ones across ``core/`` + ``api/``. A filtered
subscription ``?types=task_completed`` was rejected with HTTP 400
"Unknown event types" even though ``core/scheduler.py:901`` publishes that
exact event when the last stage of a task completes (and T-261's tests already
relied on ``task_completed``/``status_changed`` existing on the bus).

Two guards here:
1. Static: every ``publish_sync``/``_publish_internal`` type string in
   ``core/`` + ``api/`` (minus the intentionally internal
   ``subscriber_lagging``) must be listed in ``KNOWN_EVENT_TYPES`` — this makes
   the whitelist self-healing against future publish sites.
2. Route: a known type passes validation (StreamingResponse / text/event-stream);
   an unknown type is still rejected with HTTPException(400).
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from fastapi import HTTPException

from relay_server.api.v2.events import KNOWN_EVENT_TYPES, events_stream
from relay_server.models import AuthContext

REPO_ROOT = Path(__file__).resolve().parents[1]
INTERNAL_TYPES = {"subscriber_lagging"}


def _published_types() -> set[str]:
    """Collect every event type string fired via publish_sync/_publish_internal."""
    types: set[str] = set()
    for sub in ("core", "api"):
        for path in (REPO_ROOT / sub).rglob("*.py"):
            if ".venv" in path.parts or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            for match in re.finditer(r'publish_sync\(\s*"([a-z_]+)"', text):
                types.add(match.group(1))
            for match in re.finditer(r'_publish_internal\(\s*"([a-z_]+)"', text):
                types.add(match.group(1))
    return types


def _auth_context(node_id: str = "test-node") -> AuthContext:
    return AuthContext(
        token_id="token-t272",
        node_id=node_id,
        node_name="test-node",
        endpoint=None,
        capabilities=[],
        status="approved",
        role="node",
        token_type="node",
        pending=False,
    )


def test_known_types_cover_every_published_type():
    """Static guard: the whitelist covers every type the bus actually fires."""
    missing = _published_types() - INTERNAL_TYPES - KNOWN_EVENT_TYPES
    assert missing == set(), (
        "Bus publishes types missing from KNOWN_EVENT_TYPES "
        "(filtered clients would get 400): " + ", ".join(sorted(missing))
    )


def test_whitelist_has_no_dead_type():
    """Inverse guard: every listed type is actually published somewhere."""
    dead = KNOWN_EVENT_TYPES - _published_types()
    assert dead == set(), (
        "KNOWN_EVENT_TYPES lists types the bus never publishes: "
        + ", ".join(sorted(dead))
    )


def test_route_accepts_task_completed_filter():
    """The fixed regression: filtering on task_completed must not 400."""
    ctx = _auth_context()
    request = events_stream(node="test-node", types=["task_completed"], ctx=ctx)
    response = asyncio.run(request)
    assert response.media_type == "text/event-stream"


def test_route_accepts_unfiltered_subscription():
    """Unfiltered subscriptions stay valid (types=None path)."""
    ctx = _auth_context()
    response = asyncio.run(events_stream(node="test-node", types=None, ctx=ctx))
    assert response.media_type == "text/event-stream"


def test_route_still_rejects_unknown_type():
    """Unknown types keep the 400 contract."""
    ctx = _auth_context()
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            events_stream(node="test-node", types=["definitely_not_a_type"], ctx=ctx)
        )
    assert exc_info.value.status_code == 400
