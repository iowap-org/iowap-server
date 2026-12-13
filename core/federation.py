"""Federation server-side state (Fed W8: T-241/T-242/T-243/T-244).

The relay stores what the FEDNODE declares and what the SERVER OPERATOR
decides — two distinct ownership domains (DEC 2026-12-12):

* **Node-owned mirrors** (heartbeat-driven, replace-mode): the FedNode's
  capability exposures with limits (T-243, ``fed_exposures``) — the
  capability description itself is the source, no separate fed_grants model
  — and the external cluster mirror incl. pairing status (T-244,
  ``fed_external_clusters``). These are rebuilt on every heartbeat; the
  server pushes nothing, the heartbeat carries everything.
* **Relay-owned state** (admin actions): pairing decisions (``fed_pairings``,
  the Approve-Card leg of the T-113 mirror — Keys stay FedNode-side, the
  server only flips the admin status; the free-gate return path is the
  heartbeat response echo) and subscriptions (``fed_subscriptions`` — the
  FedNode consumes them via its Rückkanal, T-244/T-251).

This module is the single read/write authority for those tables so the API
surface (api/v2/discovery.py response echo, api/v2/dashboard.py federation
section, api/v2/federation.py node pull) stays thin.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Any

LOGGER = logging.getLogger(__name__)

__all__ = [
    "FED_PAIRING_STATES",
    "FED_SYNTHETIC_CAPABILITY",
    "FedExposureInvalid",
    "fed_limit_set_for_node",
    "federation_active",
    "heartbeat_response_extras",
    "list_fed_exposures",
    "replace_fed_exposures",
]


class FedExposureInvalid(ValueError):
    """Loud (422-shaped) rejection of a malformed node-declared fed payload.

    Mirrors the forward_slots contract: node-declared metadata is validated
    in-memory two-phase; a rejected declaration leaves the previous rows
    intact and NEVER blocks the heartbeat (core/discovery.py swallows the
    error and logs — presence is the heartbeat's main job).
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# T-242: the synthetic capability a FedNode advertises (like any worker
# capability) — its presence on a live node is the "FedNode angemeldet"
# signal for the dashboard Federation tab. No extra flag needed.
FED_SYNTHETIC_CAPABILITY = "federation"

# DEC 2026-12-12: pending/approved/attached/denied (same lifecycle wording
# as the Node-Auto-Anmeldung pattern).
FED_PAIRING_STATES = ("pending", "approved", "attached", "denied")


def federation_active() -> bool:
    """T-242: True while a LIVE node offers the synthetic ``federation`` capability."""
    from relay_server.core.db import get_conn, q
    from relay_server.core.status import node_live_statuses

    live = ", ".join(f"'{s}'" for s in node_live_statuses())
    conn = get_conn()
    try:
        row = conn.execute(
            q(
                f"SELECT 1 FROM node_capabilities nc JOIN nodes n"
                f" ON n.node_id = nc.node_id"
                f" WHERE nc.capability_name = ? AND n.status IN ({live})"
                f" LIMIT 1",
                (FED_SYNTHETIC_CAPABILITY,),
            )
        ).fetchone()
        return row is not None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# T-243: fed_exposures — limits as 2 fields of the capability description
# ---------------------------------------------------------------------------

# T-119 fair-use model, unit TASKS (not bytes) — exactly these three keys,
# additionalProperties-false (a foreign key would drift silently).
FED_LIMIT_KEYS = ("max_rate_per_min", "max_daily", "max_parallel")


def _parse_fed_exposures(node_id: str, capabilities: list[Any]) -> list[dict[str, Any]]:
    """Phase A of :func:`replace_fed_exposures` — validate, mutate nothing.

    A capability dict is an EXPOSURE ENTRY only when BOTH fed fields are
    present (fed_limits and fed_target_cluster); any other capability (plain
    string row, nameless row, no fed fields, only one of the two) contributes
    nothing — except an ONLY-ONE-OF-TWO declaration, which is a loud operator
    error (an exposure needs WHERE and HOW-MUCH together; half a declaration
    would silently mean something nobody agreed on).
    """
    parsed: list[dict[str, Any]] = []
    for index, entry in enumerate(capabilities):
        if not isinstance(entry, dict):
            # T-026: plain string capabilities are legal heartbeat rows —
            # they simply carry no fed fields.
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            # Nameless rows are skipped by sync_node_capabilities too.
            continue
        where = f"capabilities[{index}] '{name}'"
        has_limits = "fed_limits" in entry and entry.get("fed_limits") is not None
        has_target = "fed_target_cluster" in entry and entry.get("fed_target_cluster") is not None
        if has_limits != has_target:
            raise FedExposureInvalid(
                f"{where}: 'fed_limits' and 'fed_target_cluster' must be declared"
                " together — the limits and the target cluster are 2 fields of"
                " the capability description (an exposure needs both)"
            )
        if not has_limits:
            continue
        target = entry["fed_target_cluster"]
        if not isinstance(target, str) or not target.strip():
            raise FedExposureInvalid(
                f"{where}: 'fed_target_cluster' must be a non-empty string,"
                f" got {target!r}"
            )
        limits = entry["fed_limits"]
        if not isinstance(limits, dict):
            raise FedExposureInvalid(
                f"{where}: 'fed_limits' must be a mapping,"
                f" got {type(limits).__name__}"
            )
        for key in limits:
            if key not in FED_LIMIT_KEYS:
                raise FedExposureInvalid(
                    f"{where}: 'fed_limits' has unknown key '{key}'"
                    f" (allowed: {', '.join(FED_LIMIT_KEYS)})"
                )
        for key in FED_LIMIT_KEYS:
            if key in limits:
                value = limits[key]
                if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                    raise FedExposureInvalid(
                        f"{where}: 'fed_limits.{key}' must be an integer >= 1"
                    )
        parsed.append({"capability_name": name, "fed_target_cluster": target, "limits": limits})
    return parsed


def replace_fed_exposures(node_id: str, capabilities: list[Any]) -> int:
    """Derive + replace the node's fed_exposures rows from its capability
    dicts (T-243, ``forward_slots``-precedent replace mode).

    Two-phase: EVERY entry is parsed/validated in memory before any write, so
    a rejected declaration leaves the previous rows intact. Raises
    :class:`FedExposureInvalid` (422-shaped) on any malformed fed-declaration
    or an unknown node — core/discovery.py swallows and logs so the heartbeat
    itself stays 200 (presence is its main job; the operator fixes node.yaml).

    An EMPTY capabilities list is an explicit clear (T-240 lesson). Returns
    the number of stored rows.
    """
    from relay_server.core.db import _exec, get_conn, q

    parsed = _parse_fed_exposures(node_id, capabilities)
    conn = get_conn()
    try:
        known = conn.execute(
            q("SELECT 1 FROM nodes WHERE node_id = ? LIMIT 1", (node_id,))
        ).fetchone()
        if known is None:
            raise FedExposureInvalid(f"node '{node_id}' is not registered")
        now = datetime.now(UTC).isoformat()
        _exec(conn, "DELETE FROM fed_exposures WHERE node_id = ?", (node_id,))
        for row in parsed:
            _exec(conn,
                """
                INSERT INTO fed_exposures
                (node_id, capability_name, fed_target_cluster, limits, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    node_id,
                    row["capability_name"],
                    row["fed_target_cluster"],
                    _limits_json(row["limits"]),
                    now,
                ),
            )
        conn.commit()
        return len(parsed)
    finally:
        conn.close()


def _limits_json(limits: dict[str, Any] | None) -> str | None:
    if not limits:
        return None
    return json.dumps(limits, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def list_fed_exposures(node_id: str | None = None) -> list[dict[str, Any]]:
    """Read the exposures index back (dashboard + heartbeat response)."""
    from relay_server.core.db import _exec, get_conn

    conn = get_conn()
    try:
        if node_id is not None:
            rows = _exec(conn,
                "SELECT node_id, capability_name, fed_target_cluster, limits,"
                " updated_at FROM fed_exposures WHERE node_id = ?"
                " ORDER BY capability_name, fed_target_cluster",
                (node_id,),
            ).fetchall()
        else:
            rows = _exec(conn,
                "SELECT node_id, capability_name, fed_target_cluster, limits,"
                " updated_at FROM fed_exposures"
                " ORDER BY node_id, capability_name, fed_target_cluster",
            ).fetchall()
    finally:
        conn.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        raw = item.pop("limits")
        if raw:
            try:
                item["limits"] = json.loads(raw)
            except (json.JSONDecodeError, TypeError, ValueError):
                # D-06 readback precedent: only validating code writes the
                # TEXT — a hand-corrupted row fails loud instead of lying.
                item["limits"] = None
                LOGGER.warning("corrupt fed_exposures.limits row: %r", raw)
        else:
            item["limits"] = None
        out.append(item)
    return out


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def fed_limit_set_for_node(node_id: str) -> dict[str, Any] | None:
    """The limit set the FedNode must enforce — response echo + drift hash.

    ``{"set_hash": "sha256:<hex>", "exposures": [...]}``; ``None`` when the
    node declares no exposures. The hash is sha-256 over the CANONICAL
    (sort_keys, tight separators) JSON of the ordered exposure list, so two
    semantically identical sets hash identically and any drift hashes
    differently (T-120 limit-drift detection).
    """
    rows = list_fed_exposures(node_id=node_id)
    if not rows:
        return None
    exposures = [
        {
            "capability": row["capability_name"],
            "fed_target_cluster": row["fed_target_cluster"],
            "limits": row["limits"],
        }
        for row in rows
    ]
    digest = hashlib.sha256(_canonical_json(exposures)).hexdigest()
    return {"set_hash": f"sha256:{digest}", "exposures": exposures}


def heartbeat_response_extras(node_id: str) -> dict[str, Any]:
    """Optional response fields riding the authenticated heartbeat reply.

    T-243 (d): the limits the FedNode must enforce + the version/hash of the
    limit set (limit-drift detection). Fields are OMITTED when empty — a
    plain worker's heartbeat response is byte-identical to before the fed
    series. T-242 adds the pairing decisions echo here.
    """
    extras: dict[str, Any] = {}
    try:
        limits = fed_limit_set_for_node(node_id)
        if limits:
            extras["fed_limits"] = limits
    except Exception:
        # Response enrichment must never fail the beat.
        LOGGER.warning("fed response enrich failed for node %s", node_id, exc_info=True)
    return extras
