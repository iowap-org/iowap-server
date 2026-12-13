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

__all__ = [
    "FED_PAIRING_STATES",
    "FED_SYNTHETIC_CAPABILITY",
    "FedExposureInvalid",
    "federation_active",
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
