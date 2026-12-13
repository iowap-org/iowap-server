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
    "cluster_profile_payload",
    "delete_subscription",
    "fed_limit_set_for_node",
    "federation_active",
    "federation_clusters_payload",
    "heartbeat_response_extras",
    "list_fed_exposures",
    "list_fed_external",
    "list_fed_subscriptions",
    "pairing_decisions_reply",
    "replace_fed_exposures",
    "replace_fed_external",
    "upsert_pairing_decision",
    "upsert_subscription",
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


# ---------------------------------------------------------------------------
# T-244 mirror + T-242 approve/subscribe: relay-side fed state
# ---------------------------------------------------------------------------

_FED_EXTERNAL_ENTRY_KEYS = {"cluster_id", "label", "capabilities", "pairing"}
_FED_PAIRING_KEYS = {"transport", "cluster_id", "fingerprint", "route", "state",
                     "requested_at"}


def replace_fed_external(node_id: str, entries: list[Any]) -> int:
    """Replace the mirror of EXTERNAL CLUSTERS the FedNode sees (T-244).

    ``entries`` is the heartbeat ``fed_external[]`` — each entry
    ``{cluster_id, label?, capabilities?, pairing?}`` with an optional
    nested pairing mirror ``{transport, cluster_id, fingerprint, route,
    state, requested_at}`` (T-113 contract — NEVER key material). Unknown
    keys are LOUD (the shape is contract-locked); a rejected declaration
    leaves the previous rows intact (two-phase, forward_slots precedent)
    and the heartbeat swallows + logs the error. Replace-mode per node: an
    empty list is an explicit clear. Returns the number of stored rows.
    """
    parsed: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        where = f"fed_external[{index}]"
        if not isinstance(entry, dict):
            raise FedExposureInvalid(f"{where}: entry must be a mapping, got "
                                     f"{type(entry).__name__}")
        extra = set(entry.keys()) - _FED_EXTERNAL_ENTRY_KEYS
        if extra:
            raise FedExposureInvalid(
                f"{where}: unknown keys {', '.join(sorted(extra))}"
                " (contract: cluster_id, label, capabilities, pairing)"
            )
        cluster_id = entry.get("cluster_id")
        if not isinstance(cluster_id, str) or not cluster_id.strip():
            raise FedExposureInvalid(
                f"{where}: 'cluster_id' must be a non-empty string")
        label = entry.get("label")
        if label is not None and not isinstance(label, str):
            raise FedExposureInvalid(f"{where}: 'label' must be a string")
        capabilities = entry.get("capabilities")
        if capabilities is None:
            capabilities = []
        if not isinstance(capabilities, list) or not all(
            isinstance(item, (dict, str)) for item in capabilities
        ):
            raise FedExposureInvalid(
                f"{where}: 'capabilities' must be a list of mappings or strings")
        pairing = entry.get("pairing")
        mirror: dict[str, Any] = {}
        if pairing is not None:
            if not isinstance(pairing, dict):
                raise FedExposureInvalid(f"{where}: 'pairing' must be a mapping")
            extra = set(pairing.keys()) - _FED_PAIRING_KEYS
            if extra:
                raise FedExposureInvalid(
                    f"{where}: pairing has unknown keys"
                    f" {', '.join(sorted(extra))}")
            p_cluster = pairing.get("cluster_id", cluster_id)
            if p_cluster != cluster_id:
                raise FedExposureInvalid(
                    f"{where}: pairing.cluster_id must match the entry's"
                    f" cluster_id ({p_cluster!r} != {cluster_id!r})")
            state = pairing.get("state")
            if state is not None and state not in FED_PAIRING_STATES:
                raise FedExposureInvalid(
                    f"{where}: pairing.state {state!r} not in"
                    f" {', '.join(FED_PAIRING_STATES)}")
            fingerprint = pairing.get("fingerprint")
            if fingerprint is not None and not isinstance(fingerprint, str):
                raise FedExposureInvalid(
                    f"{where}: pairing.fingerprint must be a string")
            for fkey in ("transport", "route", "requested_at"):
                fval = pairing.get(fkey)
                if fval is not None and not isinstance(fval, str):
                    raise FedExposureInvalid(
                        f"{where}: pairing.{fkey} must be a string")
            mirror = {
                "transport": pairing.get("transport"),
                "fingerprint": fingerprint,
                "route": pairing.get("route"),
                "state": state,
                "requested_at": pairing.get("requested_at"),
            }
        parsed.append({
            "cluster_id": cluster_id,
            "label": label,
            "capabilities": capabilities,
            "mirror": mirror,
        })

    from relay_server.core.db import _exec, get_conn, q

    conn = get_conn()
    try:
        known = conn.execute(
            q("SELECT 1 FROM nodes WHERE node_id = ? LIMIT 1", (node_id,))
        ).fetchone()
        if known is None:
            raise FedExposureInvalid(f"node '{node_id}' is not registered")
        now = datetime.now(UTC).isoformat()
        _exec(conn, "DELETE FROM fed_external_clusters WHERE node_id = ?", (node_id,))
        for row in parsed:
            mirror = row["mirror"]
            _exec(conn,
                """
                INSERT INTO fed_external_clusters
                (node_id, cluster_id, label, capabilities, pairing_transport,
                 pairing_fingerprint, pairing_route, pairing_state,
                 pairing_requested_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    node_id,
                    row["cluster_id"],
                    row["label"],
                    json.dumps(row["capabilities"], ensure_ascii=False),
                    mirror.get("transport"),
                    _norm_fingerprint(mirror.get("fingerprint")),
                    mirror.get("route"),
                    mirror.get("state"),
                    mirror.get("requested_at"),
                    now,
                ),
            )
        conn.commit()
        return len(parsed)
    finally:
        conn.close()


def list_fed_external(node_id: str | None = None) -> list[dict[str, Any]]:
    """Read the external-cluster mirror back (dashboard data source)."""
    from relay_server.core.db import _exec, get_conn

    conn = get_conn()
    try:
        if node_id is not None:
            rows = _exec(conn,
                "SELECT * FROM fed_external_clusters WHERE node_id = ?"
                " ORDER BY cluster_id", (node_id,),
            ).fetchall()
        else:
            rows = _exec(conn,
                "SELECT * FROM fed_external_clusters ORDER BY cluster_id"
            ).fetchall()
    finally:
        conn.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        raw = item.get("capabilities")
        try:
            item["capabilities"] = json.loads(raw) if raw else []
        except (json.JSONDecodeError, TypeError, ValueError):
            item["capabilities"] = []
            LOGGER.warning("corrupt fed_external_clusters.capabilities: %r", raw)
        out.append(item)
    return out


def _norm_fingerprint(fingerprint: Any) -> str:
    """fingerprint is NOT NULL (PK leg) — '' when the mirror carried none."""
    return fingerprint if isinstance(fingerprint, str) and fingerprint.strip() else ""


def upsert_pairing_decision(
    cluster_id: str,
    fingerprint: Any,
    decision: str,
    transport: str | None = None,
    route: str | None = None,
) -> dict[str, Any]:
    """T-242 approve action: flip ONLY the relay-owned pairing state (DEC).

    ``decision`` must be approved|denied (loud otherwise). Same cluster_id +
    fingerprint pair approved for ANOTHER transport → state ``attached``
    (Anbinde-Approve, no second budget — DEC 2026-12-12). The state persists
    across heartbeats (the mirror is node-owned, this table is relay-owned);
    the free-gate return path is the heartbeat response echo.
    """
    if decision not in ("approved", "denied"):
        raise FedExposureInvalid(
            f"decision must be 'approved' or 'denied', got {decision!r}")
    from relay_server.core.db import _exec, get_conn, q

    fp = _norm_fingerprint(fingerprint)
    now = datetime.now(UTC).isoformat()
    conn = get_conn()
    try:
        row = conn.execute(
            q("SELECT state, transport FROM fed_pairings"
              " WHERE cluster_id = ? AND fingerprint = ?", (cluster_id, fp))
        ).fetchone()
        if row is None:
            state = decision
            _exec(conn,
                "INSERT INTO fed_pairings"
                " (cluster_id, fingerprint, transport, state, route,"
                "  created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cluster_id, fp, transport, state, route, now, now),
            )
        else:
            state = decision
            if (
                decision == "approved"
                and row["state"] in ("approved", "attached")
                and transport is not None
                and row["transport"] is not None
                and transport != row["transport"]
            ):
                # second channel, same partner: attach, no second budget.
                state = "attached"
            _exec(conn,
                "UPDATE fed_pairings SET state = ?, transport ="
                " COALESCE(?, transport), route = COALESCE(?, route),"
                " updated_at = ? WHERE cluster_id = ? AND fingerprint = ?",
                (state, transport, route, now, cluster_id, fp),
            )
        conn.commit()
        return {"cluster_id": cluster_id, "state": state}
    finally:
        conn.close()


def pairing_decisions_reply(node_id: str) -> list[dict[str, Any]]:
    """T-113 contract: the heartbeat-response echo for pending mirrors.

    For each mirror entry of THIS node whose pairing is still ``pending``,
    an existing relay-side decision (approved|denied) is echoed as
    ``{cluster_id, fingerprint, decision, transport?}``. Once the node
    re-mirrors the decided state the entry stops being pending and the echo
    stops by itself — no ack bookkeeping.
    """
    from relay_server.core.db import get_conn, q

    conn = get_conn()
    try:
        rows = conn.execute(
            q(
                "SELECT m.pairing_transport, m.pairing_fingerprint, m.cluster_id,"
                " p.state AS admin_state, p.transport AS admin_transport"
                " FROM fed_external_clusters m"
                " LEFT JOIN fed_pairings p ON p.cluster_id = m.cluster_id"
                " AND p.fingerprint = m.pairing_fingerprint"
                " WHERE m.node_id = ? AND m.pairing_state = 'pending'",
                (node_id,),
            )
        ).fetchall()
    finally:
        conn.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        if row["admin_state"] not in ("approved", "denied"):
            continue
        decision: dict[str, Any] = {
            "cluster_id": row["cluster_id"],
            "fingerprint": row["pairing_fingerprint"] or "",
            "decision": row["admin_state"],
        }
        if row["admin_transport"]:
            decision["transport"] = row["admin_transport"]
        out.append(decision)
    return out


def upsert_subscription(
    cluster_id: str, capability: str, node_id: str | None = None
) -> dict[str, Any]:
    """T-244: record this relay's subscription (the dashboard action)."""
    from relay_server.core.db import _exec, get_conn

    now = datetime.now(UTC).isoformat()
    conn = get_conn()
    try:
        _exec(conn,
            """
            INSERT INTO fed_subscriptions
            (cluster_id, capability, node_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(cluster_id, capability) DO UPDATE SET
                node_id = excluded.node_id,
                updated_at = excluded.updated_at
            """,
            (cluster_id, capability, node_id, now, now),
        )
        conn.commit()
        return {"cluster_id": cluster_id, "capability": capability}
    finally:
        conn.close()


def delete_subscription(cluster_id: str, capability: str) -> bool:
    """T-244: unsubscribe — True when a row was removed (absent → loud 404)."""
    from relay_server.core.db import _exec, get_conn

    conn = get_conn()
    try:
        cur = _exec(conn,
            "DELETE FROM fed_subscriptions WHERE cluster_id = ? AND capability = ?",
            (cluster_id, capability),
        )
        deleted = bool(cur.rowcount)
        conn.commit()
        return deleted
    finally:
        conn.close()


def list_fed_subscriptions(node_id: str | None = None) -> list[dict[str, Any]]:
    """The subscription rows, optionally scoped to the clusters one FedNode
    mirrors (the Rückkanal pull surface for W9/T-251)."""
    from relay_server.core.db import _exec, get_conn

    conn = get_conn()
    try:
        if node_id is not None:
            rows = _exec(conn,
                "SELECT s.cluster_id, s.capability, s.node_id, s.created_at,"
                " s.updated_at"
                " FROM fed_subscriptions s"
                " LEFT JOIN fed_external_clusters m"
                " ON m.cluster_id = s.cluster_id AND m.node_id = ?"
                " WHERE s.node_id = ? OR m.node_id IS NOT NULL"
                " ORDER BY s.cluster_id, s.capability",
                (node_id, node_id),
            ).fetchall()
        else:
            rows = _exec(conn,
                "SELECT cluster_id, capability, node_id, created_at, updated_at"
                " FROM fed_subscriptions ORDER BY cluster_id, capability"
            ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def _cluster_view(row: dict, subscriptions: list[dict]) -> dict[str, Any]:
    """One grid-card payload for an external cluster (T-242 layout row a)."""
    subs = [s["capability"] for s in subscriptions if s["cluster_id"] == row["cluster_id"]]
    raw_caps = row.get("capabilities") or []
    names = []
    for cap in raw_caps:
        if isinstance(cap, str):
            name = cap
        elif isinstance(cap, dict):
            name = cap.get("capability") or cap.get("name")
        else:
            name = None
        if name and name not in names:
            names.append(name)
    return {
        "cluster_id": row["cluster_id"],
        "label": row["label"],
        "node_id": row["node_id"],
        "capabilities": names,
        "capability_count": len(names),
        "subscribed": sorted(set(subs)),
        "subscribed_count": len(set(subs)),
        "pairing": {
            "state": row["pairing_state"],
            "transport": row["pairing_transport"],
            "fingerprint": row["pairing_fingerprint"] or "",
            "route": row["pairing_route"],
            "requested_at": row["pairing_requested_at"],
        },
        "updated_at": row["updated_at"],
    }


def federation_clusters_payload() -> dict[str, Any]:
    """T-242 grid source: clusters + pending pairing Approve-Cards.

    A pairing card is PENDING only when the mirror says pending AND no relay
    decision exists yet — an answered pair keeps its badge (the relay-owned
    state) but leaves the approve queue.
    """
    mirror = list_fed_external()
    subscriptions = list_fed_subscriptions()
    clusters = [_cluster_view(row, subscriptions) for row in mirror]
    seen_ids = set()
    pending = []
    for row in mirror:
        if row["pairing_state"] != "pending":
            continue
        card = {
            "cluster_id": row["cluster_id"],
            "label": row["label"],
            "node_id": row["node_id"],
            "transport": row["pairing_transport"],
            "fingerprint": row["pairing_fingerprint"] or "",
            "route": row["pairing_route"],
            "state": row["pairing_state"],
            "requested_at": row["pairing_requested_at"],
            "updated_at": row["updated_at"],
        }
        if card["cluster_id"] in seen_ids:
            continue
        seen_ids.add(card["cluster_id"])
        # relay decision already recorded?
        if _pairing_decision_state(row["cluster_id"], row["pairing_fingerprint"]):
            continue
        pending.append(card)
    return {"clusters": clusters, "pairings_pending": pending}


def _pairing_decision_state(cluster_id: str, fingerprint: Any) -> str | None:
    from relay_server.core.db import get_conn, q

    conn = get_conn()
    try:
        row = conn.execute(
            q("SELECT state FROM fed_pairings WHERE cluster_id = ? AND fingerprint = ?",
              (cluster_id, _norm_fingerprint(fingerprint))),
        ).fetchone()
        return row["state"] if row else None
    finally:
        conn.close()


def cluster_profile_payload(cluster_id: str) -> dict[str, Any] | None:
    """T-242 drill-down (cluster profile bar, node-profile.html structure).

    Aggregates the mirror rows of ALL FedNodes that declare this cluster
    (a cluster may be reachable through several), derives the route chips
    from RELAY-APPROVED channels (nur freigeschaltete Kanäle, display-only)
    and joins the releases/exposures declared FOR this target cluster.
    """
    mirror = [row for row in list_fed_external(node_id=None)
              if row["cluster_id"] == cluster_id]
    if not mirror:
        return None
    # aggregate
    label = next((row["label"] for row in mirror if row["label"]), None)
    caps: list[str] = []
    for row in mirror:
        for cap in row.get("capabilities") or []:
            name = cap if isinstance(cap, str) else (
                cap.get("capability") or cap.get("name") if isinstance(cap, dict) else None)
            if name and name not in caps:
                caps.append(name)
    subscriptions = [s["capability"] for s in list_fed_subscriptions()
                     if s["cluster_id"] == cluster_id]
    subscriptions = sorted(set(subscriptions))

    capabilities = [
        {
            "capability": name,
            "display": f"federation:{cluster_id}:{name}",
            "badge": True,
            "subscribed": name in subscriptions,
        }
        for name in caps
    ]
    # route chips: mirror pairings with a relay-side approved/attached decision
    routes: list[dict[str, Any]] = []
    route_seen: set = set()
    for row in mirror:
        if not row["pairing_route"]:
            continue
        decision = _pairing_decision_state(cluster_id, row["pairing_fingerprint"])
        if decision not in ("approved", "attached"):
            continue
        chip = {
            "route": row["pairing_route"],
            "transport": row["pairing_transport"],
            "state": decision,
        }
        key = (chip["route"], chip["transport"])
        if key not in route_seen:
            route_seen.add(key)
            routes.append(chip)
    pairing_views = [
        {
            "state": row["pairing_state"],
            "transport": row["pairing_transport"],
            "fingerprint": row["pairing_fingerprint"] or "",
            "route": row["pairing_route"],
            "requested_at": row["pairing_requested_at"],
            "admin_state": _pairing_decision_state(
                cluster_id, row["pairing_fingerprint"]
            ),
            "node_id": row["node_id"],
        }
        for row in mirror
    ]
    # releases: the exposures declared FOR this target cluster (T-243 view)
    exposure_rows = [e for e in list_fed_exposures()
                     if e["fed_target_cluster"] == cluster_id]
    releases_payload = [
        {
            "capability": e["capability_name"],
            "fed_target_cluster": e["fed_target_cluster"],
            "limits": e["limits"],
        }
        for e in exposure_rows
    ]
    if releases_payload:
        digest = hashlib.sha256(_canonical_json(releases_payload)).hexdigest()
        set_hash = f"sha256:{digest}"
    else:
        set_hash = None
    releases = [dict(r, set_hash=set_hash) for r in releases_payload]

    updated = max(row["updated_at"] for row in mirror)
    return {
        "cluster_id": cluster_id,
        "label": label,
        "federation_active": federation_active(),
        "capabilities": capabilities,
        "subscribed": subscriptions,
        "routes": routes,
        "pairing": pairing_views[0] if pairing_views else None,
        "pairings": pairing_views,
        "releases": releases,
        "limits_hash": set_hash,
        "updated_at": updated,
    }


def heartbeat_response_extras(node_id: str) -> dict[str, Any]:
    """Optional response fields riding the authenticated heartbeat reply.

    T-243 (d): the limits the FedNode must enforce + the version/hash of the
    limit set (limit-drift detection). T-113: the pairing decisions echo per
    pending mirror entry. Fields are OMITTED when empty — a plain worker's
    heartbeat response is byte-identical to before the fed series.
    """
    extras: dict[str, Any] = {}
    try:
        limits = fed_limit_set_for_node(node_id)
        if limits:
            extras["fed_limits"] = limits
        decisions = pairing_decisions_reply(node_id)
        if decisions:
            extras["pairing_decisions"] = decisions
    except Exception:
        # Response enrichment must never fail the beat.
        LOGGER.warning("fed response enrich failed for node %s", node_id, exc_info=True)
    return extras
