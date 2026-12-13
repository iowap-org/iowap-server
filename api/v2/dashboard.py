import secrets

"""Dashboard router for the relay service — static UI + API endpoints."""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from slowapi import Limiter
from slowapi.util import get_remote_address

from relay_server.api.v2.cluster import _GROUP_SEP_CH, _agg
from relay_server.api.v2.security import (
    check_dashboard_permission,
    require_dashboard_user,
)
from relay_server.config import settings
from relay_server.core.db import get_conn, q
from relay_server.core.route_registry import router as node_routes_router
from relay_server.core.status import node_live_statuses
from relay_server.core.session import (
    CSRF_MAX_AGE_SECONDS,
    MASTER_SEED_SESSION_MAX_AGE_SECONDS,
    SESSION_MAX_AGE_SECONDS,
    generate_csrf_token,
    sign_user_cookie,
)
from relay_server.core.users import (
    authenticate_master_seed,
    authenticate_user,
    change_user_password,
    create_user,
    delete_user,
    get_user_permissions,
    has_admin_user,
    list_groups,
    list_permissions,
    list_users,
    set_group_permissions,
    set_user_active,
    set_user_groups,
    set_user_password,
)
from relay_server.models import AuthContext

router = APIRouter()
limiter = Limiter(key_func=get_remote_address)

# T-075: dynamic node routes — proxy to upstream services declared by nodes.
router.include_router(node_routes_router)

# ---------------------------------------------------------------------------
# CSRF Policy:
# - GET endpoints are read-only and do not require CSRF.
# - POST/PUT/DELETE endpoints modify state and require a valid
#   X-CSRF-Token header matching the relay_csrf cookie (double-submit
#   pattern).
# - CSRF is enforced via _verify_csrf() on each mutating endpoint.
# - The relay_csrf cookie is set on GET /login (and refreshed together
#   with the session cookie after successful logins/password changes).
# ---------------------------------------------------------------------------

STATIC_DIR = Path(__file__).parent.parent.parent / "static"
USER_COOKIE = "relay_user"
CSRF_COOKIE = "relay_csrf"
CSRF_HEADER = "x-csrf-token"

def _set_user_cookie(response, user: dict, max_age: int = SESSION_MAX_AGE_SECONDS) -> None:
    """Set the signed relay_user cookie.

    ``max_age`` controls both the cookie's browser lifetime and the
    signed-token TTL. Master-seed sessions pass
    :data:`MASTER_SEED_SESSION_MAX_AGE_SECONDS` (1h) so that the
    long-lived master seed is not exposed through the browser for the
    full 7-day regular session (T-025).
    """
    response.set_cookie(
        key=USER_COOKIE,
        value=sign_user_cookie(user, max_age=max_age),
        httponly=True,
        max_age=max_age,
        samesite="lax",
        secure=settings.session_cookie_secure,
    )


def _set_csrf_cookie(response, max_age: int = CSRF_MAX_AGE_SECONDS) -> None:
    response.set_cookie(
        key=CSRF_COOKIE,
        value=generate_csrf_token(),
        httponly=False,
        max_age=max_age,
        samesite="lax",
        secure=settings.session_cookie_secure,
    )


def _clear_cookies(response) -> None:
    response.delete_cookie(
        key=USER_COOKIE,
        httponly=True,
        samesite="lax",
        secure=settings.session_cookie_secure,
    )
    response.delete_cookie(
        key=CSRF_COOKIE,
        samesite="lax",
        secure=settings.session_cookie_secure,
    )


def _verify_csrf(request: Request) -> None:
    cookie_token = request.cookies.get(CSRF_COOKIE)
    header_token = request.headers.get(CSRF_HEADER)
    # T-276 (review F-01): constant-time comparison — a short-circuiting
    # ``!=`` leaks timing on the first differing byte. Both tokens are
    # guaranteed non-empty strings by the guard above. Compare on the
    # underlying bytes: ``secrets.compare_digest`` raises TypeError for
    # str inputs with non-ASCII characters (headers/cookies are attacker
    # writable), which would turn an ordinary 403 mismatch into a 500.
    if not cookie_token or not header_token or not secrets.compare_digest(
        cookie_token.encode(), header_token.encode()
    ):
        from fastapi import HTTPException

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSRF token mismatch",
        )


@router.get("/")
async def dashboard_index():
    """Serve the public Community Dashboard (no auth required)."""
    return FileResponse(STATIC_DIR / "dashboard.html", headers={"Cache-Control": "no-cache, must-revalidate"})


def _resolve_node_identifier(value: str) -> str | None:
    """Resolve a node_name to node_id, or return the value if it's already an ID."""
    conn = get_conn()
    try:
        # Try as node_id first
        row = conn.execute(q("SELECT node_id FROM nodes WHERE node_id = ?", (value,))).fetchone()
        if row:
            return row["node_id"]
        # Try as node_name
        row = conn.execute(q("SELECT node_id FROM nodes WHERE node_name = ?", (value,))).fetchone()
        if row:
            return row["node_id"]
        return None
    finally:
        conn.close()


def _resolve_user_identifier(value: str) -> str | None:
    """Resolve a username to user_id, or return the value if it's already an ID."""
    conn = get_conn()
    try:
        row = conn.execute(q("SELECT user_id FROM users WHERE user_id = ?", (value,))).fetchone()
        if row:
            return row["user_id"]
        row = conn.execute(q("SELECT user_id FROM users WHERE username = ?", (value,))).fetchone()
        if row:
            return row["user_id"]
        return None
    finally:
        conn.close()


@router.get("/admin")
async def dashboard_admin(request: Request):
    """Serve the admin panel (login required). Redirects to login if not authenticated."""
    relay_user = request.cookies.get("relay_user")
    if not relay_user:
        return RedirectResponse(
            url="/relay/v2/dashboard/login", status_code=status.HTTP_303_SEE_OTHER
        )
    try:
        ctx = await require_dashboard_user(relay_user=relay_user)
        check_dashboard_permission(ctx, "dashboard:view")
    except HTTPException:
        return RedirectResponse(
            url="/relay/v2/dashboard/login", status_code=status.HTTP_303_SEE_OTHER
        )
    return FileResponse(STATIC_DIR / "admin.html", headers={"Cache-Control": "no-cache, must-revalidate"})


@router.get("/node/{node_id}")
async def dashboard_node_profile(node_id: str):
    """Serve the public node profile page.

    Accepts both ``node_id`` (e.g. ``3H69CMAD``) and ``node_name``
    (e.g. ``felix-cyberfox``) — the server resolves the name to an ID
    when needed.
    """
    # Resolve node_name to node_id if the given value is not a known ID.
    resolved = _resolve_node_identifier(node_id)
    if resolved is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Node not found")
    # T-193 (F-16): the active profile page is coupled to node liveness —
    # offline/pending nodes no longer serve it (S-01.3). Historical node
    # data stays readable through the cluster JSON API.
    if not _node_is_live(resolved):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Node not found")
    return FileResponse(STATIC_DIR / "node-profile.html", headers={"Cache-Control": "no-cache, must-revalidate"})


def _node_is_live(node_id: str) -> bool:
    """Return True when the node's status is in the registry's live set."""
    conn = get_conn()
    try:
        row = conn.execute(q("SELECT status FROM nodes WHERE node_id = ?", (node_id,))).fetchone()
        return bool(row) and row["status"] in node_live_statuses()
    finally:
        conn.close()


@router.get("/user/{user_id}")
async def dashboard_user_profile(user_id: str):
    """Serve the public user profile page.

    Accepts both ``user_id`` and ``username`` — the server resolves
    the name to an ID when needed.
    """
    resolved = _resolve_user_identifier(user_id)
    if resolved is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return FileResponse(STATIC_DIR / "user-profile.html", headers={"Cache-Control": "no-cache, must-revalidate"})


@router.get("/metrics")
async def dashboard_metrics_page(request: Request, ctx: AuthContext = Depends(require_dashboard_user)):
    """Eingebautes Metrics-Dashboard (HTML, T-109)."""
    check_dashboard_permission(ctx, "dashboard:view")
    return FileResponse(STATIC_DIR / "metrics.html", headers={"Cache-Control": "no-cache, must-revalidate"})


@router.get("/login")
async def dashboard_login_page() -> FileResponse:
    """Serve the login page and set a CSRF cookie for form submissions."""
    response = FileResponse(STATIC_DIR / "login.html")
    _set_csrf_cookie(response)
    return response


@router.get("/agent-readme", include_in_schema=False)
async def dashboard_agent_readme():
    """Redirect to the rendered node setup document."""
    return RedirectResponse("/relay/v2/docs/node-setup", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/static/{filename}", include_in_schema=False)
async def dashboard_static_file(filename: str):
    """Serve static assets (JS) for the dashboard HTML pages.

    Cache-Control is intentionally restrictive (no-cache / must-revalidate) so
    that JS/CSS fixes are picked up immediately by browsers instead of being
    served from the local cache after a deploy.
    """
    if "/" in filename or ".." in filename:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    path = STATIC_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return FileResponse(path, headers={"Cache-Control": "no-cache, must-revalidate"})


@router.post("/login")
@limiter.limit("5/minute")
async def dashboard_login(
    request: Request,
    mode: str = Form("user"),
    username: str = Form(""),
    password: str = Form(""),
    seed: str = Form(""),
):
    """Validate username/password or master admin seed and set session cookie.

    Master-seed login is only available while no human admin user exists.
    Once a human admin has been created, seed login is disabled to avoid
    leaking the long-lived master seed through the browser.
    """
    if mode == "seed":
        if has_admin_user() and not settings.enable_master_seed_login:
            return RedirectResponse(
                url="/relay/v2/dashboard/login?error=Seed%20login%20disabled",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        user = authenticate_master_seed(seed)
        if not user:
            return RedirectResponse(
                url="/relay/v2/dashboard/login?error=Invalid%20master%20seed",
                status_code=status.HTTP_303_SEE_OTHER,
            )
    else:
        user = authenticate_user(username, password)
        if not user:
            return RedirectResponse(
                url="/relay/v2/dashboard/login?error=Invalid%20credentials",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        if user.get("force_password_change"):
            # Issue a short-lived signed token that only allows password change.
            response = RedirectResponse(
                url="/relay/v2/dashboard/change-password",
                status_code=status.HTTP_303_SEE_OTHER,
            )
            _set_user_cookie(response, user)
            _set_csrf_cookie(response)
            return response

    if mode == "seed":
        # Master-seed sessions get a short TTL (1h) to limit exposure of
        # the long-lived master seed through the browser. The session is
        # intended only for bootstrapping the first human admin or for
        # recovery when no human admin can log in. (T-025)
        session_ttl = MASTER_SEED_SESSION_MAX_AGE_SECONDS
        csrf_ttl = MASTER_SEED_SESSION_MAX_AGE_SECONDS
        response = RedirectResponse(
            url="/relay/v2/dashboard/bootstrap", status_code=status.HTTP_303_SEE_OTHER
        )
    else:
        session_ttl = SESSION_MAX_AGE_SECONDS
        csrf_ttl = CSRF_MAX_AGE_SECONDS
        response = RedirectResponse(url="/relay/v2/dashboard/", status_code=status.HTTP_303_SEE_OTHER)
    _set_user_cookie(response, user, max_age=session_ttl)
    _set_csrf_cookie(response, max_age=csrf_ttl)
    return response


@router.get("/change-password")
async def dashboard_change_password_page(request: Request):
    """Page where users with force_password_change must set a new password."""
    response = FileResponse(STATIC_DIR / "change-password.html")
    _set_csrf_cookie(response)
    return response


@router.get("/bootstrap")
async def dashboard_bootstrap_page(request: Request, ctx: AuthContext = Depends(require_dashboard_user)):
    """Page shown after master-seed login to create the first human admin."""
    if ctx.user_id != "__master__" and not settings.enable_master_seed_login:
        return RedirectResponse("/relay/v2/dashboard/", status_code=status.HTTP_303_SEE_OTHER)
    return FileResponse(STATIC_DIR / "bootstrap.html")


@router.post("/api/bootstrap")
async def dashboard_bootstrap_create_admin(
    request: Request,
    username: str = Form(...),
    email: str = Form(""),
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """Create the first human admin while logged in via master seed."""
    _verify_csrf(request)
    if ctx.user_id != "__master__":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the master seed session can create the first admin.",
        )
    if has_admin_user() and not settings.enable_master_seed_login:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A human admin already exists.",
        )
    temp_password = secrets.token_urlsafe(16)
    user = create_user(
        username=username,
        password=temp_password,
        group_names=["admin"],
        email=email or None,
        created_by="master_seed",
        force_password_change=True,
    )
    # Bootstrap hardening: the first human admin now exists, so the plaintext
    # master_seed in config.yaml is dead weight and a latent recovery
    # credential — purge it (operator keeps their own copy, see install.sh).
    from relay_server.config import purge_master_seed
    purge_master_seed()
    # Chain: the response REPLACES the master session with the created
    # admin's session (force_password_change stays set) so bootstrap.js
    # goes straight into POST /api/me/password with the temp password as
    # a hidden current_password field - no copy/Logout/Re-Login step.
    response = JSONResponse(
        {"status": "ok", "user_id": user["user_id"], "temporary_password": temp_password}
    )
    _set_user_cookie(response, user)
    _set_csrf_cookie(response)
    return response


@router.get("/logout")
async def dashboard_logout(request: Request):
    """Clear the dashboard session cookie (GET, no CSRF required)."""
    response = RedirectResponse(
        url="/relay/v2/dashboard/", status_code=status.HTTP_303_SEE_OTHER
    )
    _clear_cookies(response)
    return response


@router.post("/logout")
async def dashboard_logout_post(request: Request) -> JSONResponse:
    """Clear the dashboard session cookies (POST, CSRF double-submit required)."""
    _verify_csrf(request)
    response = JSONResponse({"status": "ok"})
    _clear_cookies(response)
    return response


@router.get("/api/me")
async def dashboard_me(request: Request, ctx: AuthContext = Depends(require_dashboard_user)):
    """Return current dashboard user info."""
    if ctx.user_id == "__master__":
        permissions = [p["permission_name"] for p in list_permissions()]
    elif ctx.user_id:
        permissions = get_user_permissions(ctx.user_id)
    else:
        permissions = []
    return {
        "user_id": ctx.user_id,
        "username": ctx.username,
        "role": ctx.role,
        "is_master": ctx.user_id == "__master__",
        "permissions": permissions,
    }


@router.get("/api/overview")
async def dashboard_overview(request: Request, ctx: AuthContext = Depends(require_dashboard_user)):
    """Aggregated cluster overview for the dashboard."""
    check_dashboard_permission(ctx, "dashboard:view")
    from relay_server.core.status import get_category, status_color

    conn = get_conn()
    try:
        now = datetime.now(timezone.utc)
        DASHBOARD_ADMIN_NODE = "__dashboard_admin__"
        node_rows = conn.execute(
            q("SELECT node_id, node_name, endpoint, capabilities, status, role, last_seen, first_heartbeat_seen, load, queue_depth, bridge_outcomes "
            "FROM nodes ORDER BY registered_at DESC")
        ).fetchall()
        nodes = []
        online_count = 0
        for r in node_rows:
            if r["node_id"] == DASHBOARD_ADMIN_NODE:
                continue
            cap_list = _safe_json(r["capabilities"], [])
            cat = get_category(r["status"])
            nodes.append(
                {
                    "node_id": r["node_id"],
                    "node_name": r["node_name"],
                    "endpoint": r["endpoint"],
                    "capabilities": cap_list,
                    "capability_names": [c.get("name") for c in cap_list],
                    "status": r["status"],
                    "status_category": cat.value if cat else None,
                    "status_color": status_color(r["status"]),
                    "role": r["role"],
                    "last_seen": r["last_seen"],
                    "first_heartbeat_seen": r["first_heartbeat_seen"],
                    "load": r["load"],
                    "queue_depth": r["queue_depth"],
                    # T-274 P4/P6: aggregated bridge outcome counters (the
                    # node cards render them); None = never reported.
                    "bridge_outcomes": _safe_json(r["bridge_outcomes"], None),
                    "online": r["status"] == "online",
                }
            )
            if r["status"] == "online":
                online_count += 1

        task_rows = conn.execute(
            q("SELECT t.task_id, t.task_name, t.status, t.priority, t.created_at, t.completed_at, "
            "t.submitted_by, t.owner_node_id, "
            + _agg("s.claimed_by") + " AS claimed_bys "
            "FROM tasks t "
            "LEFT JOIN task_stages s ON s.task_id = t.task_id "
            "GROUP BY t.task_id ORDER BY t.created_at DESC LIMIT 50")
        ).fetchall()
        # T-248: sender + worker NAMES for the admin task table — nodes, not
        # raw IDs. Names resolve from the node rows already loaded above;
        # sender follows T-227 (tasks.submitted_by), worker = every DISTINCT
        # claimer across the task's stages, falling back to owner_node_id.
        name_map: dict = {r["node_id"]: (r["node_name"] or "") for r in node_rows}

        def _display(node_id_or_none) -> str | None:
            if not node_id_or_none:
                return None
            return name_map.get(node_id_or_none) or node_id_or_none

        tasks = []
        for r in task_rows:
            cat = get_category(r["status"])
            worker_ids: list[str] = []
            if r["claimed_bys"]:
                worker_ids = sorted(
                    {x for x in r["claimed_bys"].split(_GROUP_SEP_CH) if x}
                )
            elif r["owner_node_id"]:
                worker_ids = [r["owner_node_id"]]
            tasks.append(
                {
                    "task_id": r["task_id"],
                    "task_name": r["task_name"],
                    "status": r["status"],
                    "status_category": cat.value if cat else None,
                    "status_color": status_color(r["status"]),
                    "priority": r["priority"],
                    "created_at": r["created_at"],
                    "completed_at": r["completed_at"],
                    "sender_node_id": r["submitted_by"],
                    "sender_node_name": _display(r["submitted_by"]),
                    "worker_node_ids": worker_ids,
                    "worker_node_names": [_display(w) for w in worker_ids],
                }
            )

        status_counts = conn.execute(
            q("SELECT status, COUNT(*) as cnt FROM tasks GROUP BY status")
        ).fetchall()
        task_stats = {r["status"]: r["cnt"] for r in status_counts}

        stage_rows = conn.execute(
            q("SELECT stage_id, task_id, stage_name, capability, status, claimed_by, claimed_at "
            "FROM task_stages WHERE status IN ('pending','claimed') ORDER BY created_at DESC LIMIT 50")
        ).fetchall()
        active_stages = []
        for r in stage_rows:
            cat = get_category(r["status"])
            active_stages.append(
                {
                    "stage_id": r["stage_id"],
                    "task_id": r["task_id"],
                    "stage_name": r["stage_name"],
                    "capability": r["capability"],
                    "status": r["status"],
                    "status_category": cat.value if cat else None,
                    "status_color": status_color(r["status"]),
                    "claimed_by": r["claimed_by"],
                    "claimed_at": r["claimed_at"],
                }
            )

        artifact_rows = conn.execute(
            q("SELECT artifact_id, task_id, stage_id, name, mime_type, size_bytes, created_at "
            "FROM artifacts ORDER BY created_at DESC LIMIT 50")
        ).fetchall()
        artifacts = [
            {
                "artifact_id": r["artifact_id"],
                "task_id": r["task_id"],
                "stage_id": r["stage_id"],
                "filename": r["name"],
                "content_type": r["mime_type"],
                "size_bytes": r["size_bytes"],
                "created_at": r["created_at"],
            }
            for r in artifact_rows
        ]

        # T-215: distinct capability names across all nodes (the summary
        # card reads summary.total_capabilities; admin.js ?? 0 hid the bug).
        distinct_caps = {
            c["name"]
            for node in nodes
            for c in node["capabilities"]
            if isinstance(c, dict) and c.get("name")
        }

        return {
            "generated_at": now.isoformat(),
            "summary": {
                "total_nodes": len(nodes),
                "online_nodes": online_count,
                "total_tasks": sum(task_stats.values()),
                "task_stats": task_stats,
                "active_stages": len(active_stages),
                "total_artifacts": len(artifact_rows),
                "total_capabilities": len(distinct_caps),
            },
            "nodes": nodes,
            "tasks": tasks,
            "active_stages": active_stages,
            "artifacts": artifacts,
        }
    finally:
        conn.close()


@router.get("/api/endpoints")
async def dashboard_endpoints(request: Request, ctx: AuthContext = Depends(require_dashboard_user)):
    """Return the list of exposed v2 API endpoints."""
    check_dashboard_permission(ctx, "dashboard:view")
    return {"endpoints": _ENDPOINTS}


@router.get("/api/metrics")
async def dashboard_metrics(request: Request, ctx: AuthContext = Depends(require_dashboard_user)):
    """Aggregated metrics for the built-in metrics dashboard (T-109)."""
    check_dashboard_permission(ctx, "dashboard:view")
    from relay_server.core import metrics as _metrics
    return _metrics.collect_metrics()


@router.get("/api/events/recent")
async def dashboard_recent_events(
    request: Request,
    limit: int = Query(50, ge=1, le=200),
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """Return recent events from the in-memory event log."""
    check_dashboard_permission(ctx, "dashboard:view")
    from relay_server.core.events import event_bus

    return {"events": event_bus.recent(limit=limit)}


@router.get("/api/capabilities")
async def dashboard_capabilities(
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """Return capabilities advertised by online nodes (session-cookie auth)."""
    check_dashboard_permission(ctx, "dashboard:view")
    from relay_server.core.discovery import get_capabilities

    caps = get_capabilities(available_only=False)
    return {"capabilities": caps}


@router.get("/api/federation")
async def dashboard_federation_active(
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """T-242: Federation tab visibility flag.

    ``True`` while a live node advertises the synthetic ``federation``
    capability (the FedNode-angemeldet signal — see core/federation.py).
    """
    check_dashboard_permission(ctx, "dashboard:view")
    from relay_server.core.federation import federation_active

    return {"active": federation_active()}


@router.get("/api/federation/clusters")
async def dashboard_federation_clusters(
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """T-242: the cluster grid + pending pairing Approve-Cards.

    Data source is the FedNode's heartbeat mirror (fed_external_clusters),
    NOT the relay — the relay pushes nothing, it answers.
    """
    check_dashboard_permission(ctx, "dashboard:view")
    from relay_server.core.federation import federation_clusters_payload

    return federation_clusters_payload()


@router.get("/api/federation/cluster/{cluster_id}")
async def dashboard_federation_cluster_profile(
    cluster_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """T-242: cluster drill-down payload (the nodePageOverlay iframe view).

    Capabilities are displayed namespaced (``federation:<cluster_id>:
    <capability>`` + badge, DEC 2026-12-12); Releases are the exposures
    declared FOR this target cluster incl. limits + hash (T-243, display-only).
    """
    check_dashboard_permission(ctx, "dashboard:view")
    from relay_server.core.federation import cluster_profile_payload

    payload = cluster_profile_payload(cluster_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="Cluster not found")
    return payload


@router.post("/api/federation/cluster/{cluster_id}/pairing")
async def dashboard_federation_pairing_action(
    cluster_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """T-242: Approve/Deny a pending pairing (Node-Auto-Anmeldung pattern).

    Flips ONLY the relay-owned fed_pairings state (DEC 2026-12-12); keys stay
    FedNode-side. The FedNode learns the decision via the heartbeat response
    echo (pairing_decisions[]). A second transport on the same
    cluster+fingerprint is an attach-approve (state ``attached``).
    """
    _verify_csrf(request)
    check_dashboard_permission(ctx, "dashboard:view")
    from relay_server.core.federation import (
        cluster_profile_payload,
        upsert_pairing_decision,
    )

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "JSON body required") from exc
    fingerprint = payload.get("fingerprint")
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        raise HTTPException(422, "fingerprint must be a non-empty string")
    decision = payload.get("decision")
    if decision not in ("approved", "denied"):
        raise HTTPException(422, "decision must be 'approved' or 'denied'")
    transport = payload.get("transport")
    route = payload.get("route")
    if transport is not None and not isinstance(transport, str):
        raise HTTPException(422, "transport must be a string")
    if route is not None and not isinstance(route, str):
        raise HTTPException(422, "route must be a string")
    if cluster_profile_payload(cluster_id) is None:
        raise HTTPException(404, "Cluster not found")
    return upsert_pairing_decision(
        cluster_id, fingerprint, decision, transport=transport, route=route
    )


@router.post("/api/federation/cluster/{cluster_id}/subscribe")
async def dashboard_federation_subscribe(
    cluster_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """T-244: Subscription-Aktion — writes ``fed_subscriptions``.

    The subscribing party is THIS relay (the row identity is cluster +
    capability server-wide); ``node_id`` records the FedNode the cluster is
    reachable through, taken from the mirror row. The FedNode consumes the
    list via its Rückkanal pull — the server pushes nothing.
    """
    _verify_csrf(request)
    check_dashboard_permission(ctx, "dashboard:view")
    from relay_server.core.federation import (
        cluster_profile_payload,
        upsert_subscription,
    )

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "JSON body required") from exc
    capability = payload.get("capability")
    if not isinstance(capability, str) or not capability.strip():
        raise HTTPException(422, "capability must be a non-empty string")
    profile = cluster_profile_payload(cluster_id)
    if profile is None:
        raise HTTPException(404, "Cluster not found")
    names = {c["capability"] for c in profile["capabilities"]}
    if capability not in names:
        raise HTTPException(
            422, f"capability '{capability}' is not offered by cluster '{cluster_id}'"
        )
    node_id = (profile["pairing"] or {}).get("node_id")
    return upsert_subscription(cluster_id, capability, node_id)


@router.post("/api/federation/cluster/{cluster_id}/unsubscribe")
async def dashboard_federation_unsubscribe(
    cluster_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """T-244: reverse of subscribe — deleting an absent row is loud (404)."""
    _verify_csrf(request)
    check_dashboard_permission(ctx, "dashboard:view")
    from relay_server.core.federation import delete_subscription

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "JSON body required") from exc
    capability = payload.get("capability")
    if not isinstance(capability, str) or not capability.strip():
        raise HTTPException(422, "capability must be a non-empty string")
    if not delete_subscription(cluster_id, capability):
        raise HTTPException(
            404, f"no subscription for '{capability}' at cluster '{cluster_id}'"
        )
    return {"cluster_id": cluster_id, "capability": capability, "subscribed": False}


@router.get("/federation/cluster/{cluster_id}")
async def dashboard_federation_cluster_page(cluster_id: str):
    """T-242: the cluster profile page — the target of the ``.cluster-card``
    overlay iframe (same mechanism as ``/node/{name}`` → node-profile.html).
    Unknown clusters 404 (liveness-coupled, T-193 F-16 precedent)."""
    from relay_server.core.federation import cluster_profile_payload

    if cluster_profile_payload(cluster_id) is None:
        raise HTTPException(status_code=404, detail="Cluster not found")
    return FileResponse(
        STATIC_DIR / "cluster-profile.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


# ---------------------------------------------------------------------------
# T-164/T-165: transfer-ladder config + bridge-availability ampel
# ---------------------------------------------------------------------------


def _bridge_available() -> tuple[bool, list[str]]:
    """Return (bridge_available, bridge_node_ids).

    Bridge is available when at least one node is approved/online AND
    advertises a capability whose ``upload_modes`` contains ``bridge``.
    """
    from relay_server.core.discovery import get_capabilities

    caps = get_capabilities(available_only=True)
    node_ids: set[str] = set()
    for cap in caps:
        modes = cap.get("upload_modes") or []
        if "bridge" not in modes:
            continue
        for n in cap.get("nodes", []):
            if n.get("available"):
                node_ids.add(n.get("node_id"))
    return (len(node_ids) > 0, sorted(node_ids))


@router.get("/api/transfer-status")
async def dashboard_transfer_status(
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """T-164/T-165: transfer-ladder config + bridge-availability ampel.

    Returns the current ladder thresholds, the artifact TTL and whether a
    storage node with bridge support is currently online (green/red
    ampel). Read-only — needs ``dashboard:view``.
    """
    check_dashboard_permission(ctx, "dashboard:view")
    bridge_ok, bridge_nodes = _bridge_available()
    return {
        "bridge_available": bridge_ok,
        "bridge_nodes": bridge_nodes,
        "max_inline_bytes": settings.max_inline_bytes,
        "max_artifact_bytes": settings.max_artifact_bytes,
        "max_payload_bytes": settings.max_payload_bytes,
        "artifact_ttl_days": settings.artifact_ttl_days,
    }


# Constraints enforced by the sliders (and the POST handler).
_INLINE_MAX = 50 * 1024 * 1024        # 50 MB upper bound for the inline slider
_ARTIFACT_MIN = 10 * 1024 * 1024      # 10 MB lower bound for the artifact slider
_ARTIFACT_MAX = 2 * 1024 * 1024 * 1024  # 2 GB upper bound
_TTL_MIN = 1.0
_TTL_MAX = 90.0


def _validate_ladder(inline: int, artifact: int, ttl: float) -> None:
    """Validate the ladder constraints; raise HTTPException 400 on violation."""
    if inline <= 0:
        raise HTTPException(400, "max_inline_bytes must be > 0")
    if inline > _INLINE_MAX:
        raise HTTPException(400, f"max_inline_bytes must be <= {_INLINE_MAX}")
    if artifact < _ARTIFACT_MIN:
        raise HTTPException(400, f"max_artifact_bytes must be >= {_ARTIFACT_MIN}")
    if artifact > _ARTIFACT_MAX:
        raise HTTPException(400, f"max_artifact_bytes must be <= {_ARTIFACT_MAX}")
    if inline >= artifact:
        raise HTTPException(400, "max_inline_bytes must be < max_artifact_bytes")
    if inline * 1.4 >= settings.max_payload_bytes:
        raise HTTPException(
            400,
            f"max_inline_bytes × 1.4 (base64-Overhead) must be < "
            f"max_payload_bytes ({settings.max_payload_bytes})",
        )
    if ttl < _TTL_MIN:
        raise HTTPException(400, f"artifact_ttl_days must be >= {_TTL_MIN}")
    if ttl > _TTL_MAX:
        raise HTTPException(400, f"artifact_ttl_days must be <= {_TTL_MAX}")


@router.post("/api/transfer-config")
async def dashboard_set_transfer_config(
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """T-164/T-165: edit the transfer-ladder config (sliders in the admin UI).

    Accepts form fields ``max_inline_bytes``, ``max_artifact_bytes`` and
    ``artifact_ttl_days``. Validates the ladder constraints, persists the
    overrides to the ``settings_override`` table and applies them to the
    live ``settings`` object. Requires ``system:config`` + CSRF.
    """
    _verify_csrf(request)
    check_dashboard_permission(ctx, "system:config")
    from relay_server.core.db import (
        apply_settings_overrides,
        log_audit_event,
        set_settings_override,
    )

    form = await request.form()
    inline_raw = form.get("max_inline_bytes")
    artifact_raw = form.get("max_artifact_bytes")
    ttl_raw = form.get("artifact_ttl_days")

    # Parse — missing fields keep the current value (no-op for that key).
    inline = int(inline_raw) if inline_raw not in (None, "") else settings.max_inline_bytes
    artifact = int(artifact_raw) if artifact_raw not in (None, "") else settings.max_artifact_bytes
    ttl = float(ttl_raw) if ttl_raw not in (None, "") else settings.artifact_ttl_days

    _validate_ladder(inline, artifact, ttl)

    updated_by = ctx.user_id if hasattr(ctx, "user_id") else None
    set_settings_override("max_inline_bytes", str(inline), updated_by=updated_by)
    set_settings_override("max_artifact_bytes", str(artifact), updated_by=updated_by)
    set_settings_override("artifact_ttl_days", str(ttl), updated_by=updated_by)
    apply_settings_overrides()

    log_audit_event(
        actor_id=ctx.user_id if hasattr(ctx, "user_id") else "dashboard",
        action="transfer_config_update",
        resource_type="settings",
        details=f"max_inline_bytes={inline}, max_artifact_bytes={artifact}, artifact_ttl_days={ttl}",
    )
    return {"status": "ok", "max_inline_bytes": inline,
            "max_artifact_bytes": artifact, "artifact_ttl_days": ttl}


@router.post("/api/task-submit")
async def dashboard_task_submit(
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """Submit a task from a node page (session-cookie auth).

    Expects JSON body::

        {"capability": "image.generate.mflux", "payload": {"prompt": "..."}}

    Returns the same response as ``POST /relay/v2/scheduler/task-simple``.
    """
    check_dashboard_permission(ctx, "dashboard:view")
    # T-280: submissions create tasks — same gate family as the write
    # paths; viewer groups (dashboard:view only) stay read-only, the
    # tasks:create seed already exists (core/db.py).
    check_dashboard_permission(ctx, "tasks:create")
    _verify_csrf(request)
    body = await request.json()
    capability = body.get("capability")
    payload = body.get("payload", {})
    if not capability:
        raise HTTPException(status_code=400, detail="capability is required")

    from relay_server.api.v2.scheduler import scheduler_create_simple_task
    from relay_server.models import SimpleTaskRequest

    task_req = SimpleTaskRequest(capability=capability, payload=payload)
    return await scheduler_create_simple_task(task_req, ctx)


def _redact_task_detail(task: Dict[str, Any], ctx: AuthContext) -> Dict[str, Any]:
    """T-277 (P1-02, Option 1): scope the task-detail response.

    Task payload/result and the T-052 mini-chat notes are sensitive
    (prompt/chat content). They stay visible to admin sessions, the
    master seed session, and the task's sender (``submitted_by``) or
    owner (``owner_node_id``) — human AuthContexts carry
    ``node_id == user_id`` (api/v2/security.py), so the sender/owner
    check matches the T-227 node semantics exactly. Everyone else sees
    metadata only: stage ``payload`` / ``result`` nulled (the keys stay
    present, schema-stable for dashboard consumers), ``notes`` emptied.
    """
    if ctx.role == "admin":
        return task
    user_ref = ctx.user_id
    if task.get("submitted_by") == user_ref or task.get("owner_node_id") == user_ref:
        return task
    redacted = dict(task)
    redacted["stages"] = [
        {**stage, "payload": None, "result": None}
        for stage in task.get("stages", [])
    ]
    redacted["notes"] = []
    return redacted


@router.get("/api/tasks/{task_id}")
async def dashboard_get_task(
    task_id: str,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """Get task status from a node page (session-cookie auth).

    Returns the same response as ``GET /relay/v2/scheduler/tasks/{task_id}``
    but accepts a dashboard session cookie instead of a node token.
    """
    check_dashboard_permission(ctx, "dashboard:view")
    if ctx.role != "admin":
        # T-277 (paper F4): the detail view additionally requires the
        # tasks:view permission — it was carried by viewer/user groups
        # but never checked on this path.
        check_dashboard_permission(ctx, "tasks:view")
    from relay_server.core.scheduler import Scheduler

    task = Scheduler.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return _redact_task_detail(task, ctx)


# --- RBAC MANAGEMENT ---


@router.get("/api/users")
async def dashboard_list_users(
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """List human users."""
    check_dashboard_permission(ctx, "users:manage")
    return {"users": list_users()}


@router.post("/api/users")
async def dashboard_create_user(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    email: str = Form(""),
    groups: str = Form("user"),
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """Create a new human user. Requires users:manage permission."""
    _verify_csrf(request)
    check_dashboard_permission(ctx, "users:manage")
    group_list = [g.strip() for g in groups.split(",") if g.strip()]
    created_by = ctx.username or ctx.node_id
    user = create_user(
        username=username,
        password=password,
        group_names=group_list,
        email=email or None,
        created_by=created_by,
    )
    return user


@router.post("/api/users/{user_id}/groups")
async def dashboard_set_user_groups(
    request: Request,
    user_id: str,
    groups: str = Form(...),
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """Set groups for a user."""
    _verify_csrf(request)
    check_dashboard_permission(ctx, "users:manage")
    group_list = [g.strip() for g in groups.split(",") if g.strip()]
    set_user_groups(user_id, group_list)
    return {"status": "ok"}


@router.post("/api/me/password")
async def dashboard_change_own_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """Change the current user's own password and refresh the session cookie."""
    _verify_csrf(request)
    change_user_password(ctx.user_id, current_password, new_password)
    # Refresh the user cookie so the middleware no longer sees force_password_change=True.
    user = {"user_id": ctx.user_id, "username": ctx.username, "groups": ctx.groups}
    response = JSONResponse({"status": "ok", "redirect_url": "/relay/v2/dashboard/"})
    _set_user_cookie(response, user)
    _set_csrf_cookie(response)
    return response


@router.post("/api/users/{user_id}/password")
async def dashboard_set_user_password(
    request: Request,
    user_id: str,
    password: str = Form(...),
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """Reset a user's password."""
    _verify_csrf(request)
    check_dashboard_permission(ctx, "users:manage")
    set_user_password(user_id, password)
    return {"status": "ok"}


@router.post("/api/users/{user_id}/active")
async def dashboard_set_user_active(
    request: Request,
    user_id: str,
    active: bool = Form(...),
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """Activate or deactivate a user."""
    _verify_csrf(request)
    check_dashboard_permission(ctx, "users:manage")
    set_user_active(user_id, active)
    return {"status": "ok"}


@router.delete("/api/users/{user_id}")
async def dashboard_delete_user(
    request: Request,
    user_id: str,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """Delete a human user."""
    _verify_csrf(request)
    check_dashboard_permission(ctx, "users:manage")
    delete_user(user_id)
    return {"status": "deleted", "user_id": user_id}


@router.get("/api/groups")
async def dashboard_list_groups(
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """List groups and their permissions."""
    check_dashboard_permission(ctx, "groups:manage")
    return {"groups": list_groups()}


@router.get("/api/permissions")
async def dashboard_list_permissions(
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """List all available permissions."""
    check_dashboard_permission(ctx, "groups:manage")
    return {"permissions": list_permissions()}


@router.post("/api/groups/{group_id}/permissions")
async def dashboard_set_group_permissions(
    request: Request,
    group_id: str,
    permissions: str = Form(...),
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """Set permissions for a group."""
    _verify_csrf(request)
    check_dashboard_permission(ctx, "groups:manage")
    perm_list = [p.strip() for p in permissions.split(",") if p.strip()]
    set_group_permissions(group_id, perm_list)
    return {"status": "ok"}


def _safe_json(value: Any, default: Any):
    if not value:
        return default
    try:
        return json.loads(value)
    except Exception:
        return default


_ENDPOINTS = [
    {
        "method": "GET",
        "path": "/health",
        "auth": "none",
        "description": "Health check and basic status",
    },
    {
        "method": "POST",
        "path": "/relay/v2/auth/register",
        "auth": "none",
        "description": "Register a worker/service node in pending state",
    },
    {
        "method": "POST",
        "path": "/relay/v2/auth/register-admin",
        "auth": "bootstrap secret",
        "description": "Register an admin node using the master admin seed",
    },
    {
        "method": "POST",
        "path": "/relay/v2/auth/refresh",
        "auth": "bearer",
        "description": "Refresh runtime token",
    },
    {
        "method": "GET",
        "path": "/relay/v2/admin/nodes",
        "auth": "dashboard",
        "description": "List all registered nodes (requires dashboard:view)",
    },
    {
        "method": "POST",
        "path": "/relay/v2/admin/nodes/{node_id}/approve",
        "auth": "dashboard",
        "description": "Approve a pending node (requires nodes:approve)",
    },
    {
        "method": "POST",
        "path": "/relay/v2/admin/nodes/{node_id}/token",
        "auth": "dashboard",
        "description": "Issue a new runtime token for an approved/offline node (requires nodes:token)",
    },
    {
        "method": "GET",
        "path": "/relay/v2/discovery/nodes",
        "auth": "bearer",
        "description": "List nodes with optional status/capability filters",
    },
    {
        "method": "GET",
        "path": "/relay/v2/discovery/capabilities",
        "auth": "bearer",
        "description": "Query available capabilities",
    },
    {
        "method": "POST",
        "path": "/relay/v2/discovery/heartbeat",
        "auth": "bearer",
        "description": "Send heartbeat from a node",
    },
    {
        "method": "GET",
        "path": "/relay/v2/presence/list",
        "auth": "bearer",
        "description": "List presence records",
    },
    {
        "method": "GET",
        "path": "/relay/v2/presence/{node_id}",
        "auth": "bearer",
        "description": "Get presence for a node",
    },
    {
        "method": "POST",
        "path": "/relay/v2/presence/update",
        "auth": "bearer",
        "description": "Update presence",
    },
    {
        "method": "POST",
        "path": "/relay/v2/scheduler/tasks",
        "auth": "bearer",
        "description": "Submit a new task",
    },
    {
        "method": "GET",
        "path": "/relay/v2/scheduler/tasks",
        "auth": "bearer",
        "description": "List tasks",
    },
    {
        "method": "GET",
        "path": "/relay/v2/scheduler/tasks/{task_id}",
        "auth": "bearer",
        "description": "Get task details",
    },
    {
        "method": "POST",
        "path": "/relay/v2/scheduler/claim",
        "auth": "bearer",
        "description": "Claim next available stage",
    },
    {
        "method": "POST",
        "path": "/relay/v2/scheduler/tasks/{task_id}/stages/{stage_id}/complete",
        "auth": "bearer",
        "description": "Complete a stage",
    },
    {
        "method": "POST",
        "path": "/relay/v2/artifacts/upload",
        "auth": "bearer",
        "description": "Upload an artifact",
    },
    {
        "method": "GET",
        "path": "/relay/v2/artifacts/{artifact_id}",
        "auth": "bearer",
        "description": "Download an artifact",
    },
    {
        "method": "GET",
        "path": "/relay/v2/events/stream",
        "auth": "bearer",
        "description": "Server-Sent Events stream",
    },
    {
        "method": "GET",
        "path": "/relay/v2/dashboard/",
        "auth": "admin",
        "description": "Web dashboard HTML",
    },
    {
        "method": "GET",
        "path": "/relay/v2/dashboard/login",
        "auth": "none",
        "description": "Dashboard login page",
    },
    {
        "method": "POST",
        "path": "/relay/v2/dashboard/login",
        "auth": "none",
        "description": "Dashboard login endpoint",
    },
    {
        "method": "POST",
        "path": "/relay/v2/dashboard/logout",
        "auth": "admin",
        "description": "Dashboard logout endpoint",
    },
    {
        "method": "GET",
        "path": "/relay/v2/dashboard/api/overview",
        "auth": "admin",
        "description": "Dashboard overview JSON",
    },
    {
        "method": "GET",
        "path": "/relay/v2/dashboard/api/metrics",
        "auth": "admin",
        "description": "Bundled metrics JSON for the built-in metrics dashboard (T-109)",
    },
    {
        "method": "GET",
        "path": "/relay/v2/dashboard/metrics",
        "auth": "admin",
        "description": "Built-in metrics dashboard HTML page (T-109)",
    },
    {
        "method": "GET",
        "path": "/relay/v2/dashboard/api/endpoints",
        "auth": "admin",
        "description": "API endpoint listing",
    },
    {
        "method": "GET",
        "path": "/relay/v2/dashboard/api/events/recent",
        "auth": "admin",
        "description": "Recent SSE events",
    },
    {
        "method": "GET",
        "path": "/relay/v2/dashboard/api/capabilities",
        "auth": "admin",
        "description": "Capabilities advertised by online nodes",
    },
    {
        "method": "POST",
        "path": "/relay/v2/dashboard/api/task-submit",
        "auth": "admin",
        "description": "Submit a simple task from a node page (session-cookie auth)",
    },
    {
        "method": "GET",
        "path": "/relay/v2/dashboard/api/tasks/{task_id}",
        "auth": "admin",
        "description": "Task status for a node page (session-cookie auth)",
    },
]


# --- T-181: scheduler claim settings (adaptive, no restart) ------------

@router.get("/api/scheduler-config")
async def dashboard_get_scheduler_config(
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """T-181: current scheduler claim settings for the admin sliders."""
    check_dashboard_permission(ctx, "system:config")
    return {
        "claim_ttl_seconds": settings.claim_ttl_seconds,
        "max_retries": settings.max_retries,
    }


@router.post("/api/scheduler-config")
async def dashboard_set_scheduler_config(
    request: Request,
    ctx: AuthContext = Depends(require_dashboard_user),
):
    """T-181: edit claim_ttl_seconds / max_retries (admin sliders).

    Values persist to ``settings_override`` and are applied to the live
    settings object immediately (no restart). apply_settings_overrides()
    also re-registers the claim-TTL watchdog with the fresh interval.
    """
    _verify_csrf(request)
    check_dashboard_permission(ctx, "system:config")
    from relay_server.core.db import (
        apply_settings_overrides,
        log_audit_event,
        set_settings_override,
    )

    form = await request.form()
    ttl_raw = form.get("claim_ttl_seconds")
    retry_raw = form.get("max_retries")

    ttl = int(ttl_raw) if ttl_raw not in (None, "") else settings.claim_ttl_seconds
    retry = int(retry_raw) if retry_raw not in (None, "") else settings.max_retries

    if not 60 <= ttl <= 300:
        raise HTTPException(400, "claim_ttl_seconds must be between 60 and 300")
    if not 0 <= retry <= 10:
        raise HTTPException(400, "max_retries must be between 0 and 10")

    updated_by = ctx.user_id if hasattr(ctx, "user_id") else None
    set_settings_override("claim_ttl_seconds", str(ttl), updated_by=updated_by)
    set_settings_override("max_retries", str(retry), updated_by=updated_by)
    apply_settings_overrides()

    log_audit_event(
        actor_id=ctx.user_id if hasattr(ctx, "user_id") else "dashboard",
        action="scheduler_config_update",
        resource_type="settings",
        details=f"claim_ttl_seconds={ttl}, max_retries={retry}",
    )
    return {"status": "ok", "claim_ttl_seconds": ttl, "max_retries": retry}
