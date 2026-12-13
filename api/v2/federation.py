"""Federation node-facing API (T-244): what the FEDNODE asks, the relay answers.

The server pushes NOTHING (route_registry-T-075 principle): the FedNode's
Rückkanal is a pull — this router carries the pull surface for the mirror
states the relay owns (fed_subscriptions). Node-token auth (get_auth_context)
matches the discovery heartbeat; the FedNode needs no dashboard session.

The dashboard-facing federation surface lives in api/v2/dashboard.py; the
declared CHANNEL routes (e.g. /fed/v1/external) ride the standard T-075
node_routes registry and are proxied by core/route_registry.py — nothing
new here.
"""

from typing import Optional

from fastapi import APIRouter, Depends, Query

from relay_server.api.v2.security import AuthContext, get_auth_context
from relay_server.core.federation import list_fed_subscriptions

router = APIRouter()


@router.get("/subscriptions")
async def federation_subscriptions(
    node_id: Optional[str] = Query(None, description="Override view (admin/debug aid)"),
    ctx: AuthContext = Depends(get_auth_context),
):
    """T-244: the FedNode pulls its reachable subscriptions.

    Returns the rows whose cluster is mirrored through the CALLING FedNode
    (or rows explicitly routed through it); the optional ``node_id`` query is
    a scoped debug view for operators. The FedNode reconciles this into its
    own subscription bookkeeping (W9/T-251 will be the node-side consumer).
    """
    subscriptions = list_fed_subscriptions(node_id=node_id or ctx.node_id)
    return {"subscriptions": subscriptions, "viewer": ctx.node_id}
