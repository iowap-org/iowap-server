/* T-242: cluster-profile page — the cluster drill-down within the admin
   overlay (structure mirrors node-profile.js; the data comes from
   GET /relay/v2/dashboard/api/federation/cluster/{cluster_id}). */

function getCsrfToken() {
  const m = document.cookie.match(/(?:^|;\s*)relay_csrf=([^;]+)/);
  return m ? decodeURIComponent(m[1]) : "";
}

async function fetchJson(path, opts = {}) {
  const res = await fetch(path, {
    headers: {
      ...opts.headers,
      Accept: "application/json",
      "X-CSRF-Token": getCsrfToken(),
    },
    ...opts,
  });
  if (res.status === 401 || res.status === 403) {
    location.href = "/relay/v2/dashboard/login";
    return new Promise(() => {});
  }
  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    throw new Error(`${res.status} ${text || res.statusText}`);
  }
  return res.json();
}

async function postJson(path, body) {
  return fetchJson(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

function escHtml(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}

function escAttr(v) { return escHtml(v); }

function fedMsg(text, isError) {
  const el = document.getElementById("fedMsg");
  el.hidden = false;
  el.textContent = text;
  el.style.color = isError ? "var(--bad, #c22)" : "var(--ok, #2a5)";
}

const PAIRING_STATE_LABELS = {
  pending: "⏳ pending",
  approved: "🟢 approved",
  attached: "🔗 attached",
  denied: "⛔ denied",
};

function clusterIdFromPath() {
  // /relay/v2/dashboard/federation/cluster/{cluster_id}
  const parts = window.location.pathname.split("/").filter(Boolean);
  return decodeURIComponent(parts[parts.length - 1]);
}

function renderStats(p) {
  const subs = p.subscribed ? p.subscribed.length : 0;
  const rel = (p.releases || []).length;
  const stats = [
    ["Capabilities", (p.capabilities || []).length, ""],
    ["Subscribed", subs, "info"],
    ["Releases declared", rel, ""],
    ["Limits-Hash", (p.limits_hash || "—").slice(0, 19) + "…", "sm mono"],
    ["Last mirror update", p.updated_at || "—", "sm"],
  ];
  document.getElementById("stats").innerHTML = stats
    .map(([k, v, cls]) => `
      <div class="meta"><div class="lbl">${escHtml(k)}</div>
      <div class="val ${cls}">${escHtml(v)}</div></div>`)
    .join("");
}

function renderRouteChips(p) {
  const routes = p.routes || [];
  const section = document.getElementById("routesSection");
  const box = document.getElementById("routes");
  if (!routes.length) {
    section.hidden = true;
    box.style.display = "none";
    return;
  }
  section.hidden = false;
  box.style.display = "flex";
  box.innerHTML = routes
    .map((r) => `
      <span class="route-chip" title="freigeschalteter Kanal (${escAttr(r.state)})">
        🔓 ${escHtml(r.transport || "channel")}: <code>${escHtml(r.route)}</code>
      </span>`)
    .join("");
}

function renderCapabilities(p) {
  const caps = p.capabilities || [];
  const grid = document.getElementById("capabilities");
  if (!caps.length) {
    grid.innerHTML = '<p class="empty">No capabilities mirrored for this cluster.</p>';
    return;
  }
  grid.innerHTML = caps
    .map((c) => `
      <div class="cap-card federation-cap" data-capability="${escAttr(c.capability)}">
        <div class="cap-name">
          <span class="fed-badge" title="importierte Capability (DEC 2026-12-12)">🌐 fed</span>
          ${escHtml(c.display)}
        </div>
        <div class="node-caps">
          <span class="tag ${c.subscribed ? "info" : "muted"}">${c.subscribed ? "subscribed" : "not subscribed"}</span>
        </div>
        <div class="card-actions">
          ${c.subscribed
            ? `<button class="btn btn-danger fed-unsub-btn" data-capability="${escAttr(c.capability)}">Unsubscribe</button>`
            : `<button class="btn btn-primary fed-sub-btn" data-capability="${escAttr(c.capability)}">Subscribe</button>`}
        </div>
      </div>`)
    .join("");
}

function renderReleases(p) {
  const rows = p.releases || [];
  document.querySelector("#releases tbody").innerHTML =
    rows.map((r) => `
      <tr>
        <td>${escHtml(r.capability)}</td>
        <td class="mono">${escHtml(r.fed_target_cluster)}</td>
        <td class="mono">${escHtml(Object.keys(r.limits || {}).length ?
          JSON.stringify(r.limits) : "(unlimited)")}</td>
        <td class="mono">${escHtml(r.set_hash || "—")}</td>
      </tr>`)
      .join("") || '<tr><td colspan="4" class="empty">No releases declared for this cluster (limits are fed-node owned, display-only — DEC 2026-12-12).</td></tr>';
}

function renderPairings(p) {
  const views = (p.pairings && p.pairings.length) ? p.pairings : [];
  document.querySelector("#pairings tbody").innerHTML =
    views.map((v) => `
      <tr>
        <td>${escHtml(v.transport || "—")}</td>
        <td class="mono">${escHtml(v.fingerprint || "—")}</td>
        <td class="mono">${escHtml(v.route || "—")}</td>
        <td><span class="tag muted">${escHtml(PAIRING_STATE_LABELS[v.state] || v.state || "—")}</span></td>
        <td>${v.admin_state
          ? `<span class="tag ${v.admin_state === "denied" ? "bad" : "info"}">${escHtml(v.admin_state)}</span>`
          : '<span class="tag muted">undecided</span>'}</td>
        <td>${escHtml(v.requested_at || "—")}</td>
      </tr>`)
      .join("") || '<tr><td colspan="6" class="empty">No pairing mirror entries.</td></tr>';
}

async function loadProfile() {
  const clusterId = clusterIdFromPath();
  let p;
  try {
    p = await fetchJson(`/relay/v2/dashboard/api/federation/cluster/${encodeURIComponent(clusterId)}`);
  } catch (err) {
    document.getElementById("clusterName").textContent = "cluster unavailable";
    fedMsg(`Profile could not be loaded: ${err.message}`, true);
    return;
  }
  document.getElementById("clusterName").textContent = p.label || clusterId;
  document.getElementById("clusterId").textContent = clusterId;
  const admin = (p.pairing || {}).admin_state;
  const state = admin || (p.pairing || {}).state || "—";
  document.getElementById("pairingPill").innerHTML =
    `<span class="status-dot"></span> ${escHtml(PAIRING_STATE_LABELS[state] || state)}`;
  renderStats(p);
  renderRouteChips(p);
  renderCapabilities(p);
  renderReleases(p);
  renderPairings(p);
}

document.addEventListener("click", async (e) => {
  const sub = e.target.closest(".fed-sub-btn");
  const unsub = e.target.closest(".fed-unsub-btn");
  if (!sub && !unsub) return;
  const btn = sub || unsub;
  const clusterId = clusterIdFromPath();
  const capability = btn.dataset.capability;
  const action = sub ? "subscribe" : "unsubscribe";
  btn.disabled = true;
  try {
    await postJson(
      `/relay/v2/dashboard/api/federation/cluster/${encodeURIComponent(clusterId)}/${action}`,
      { capability },
    );
    fedMsg(sub
      ? `Subscribed: federation:${clusterId}:${capability}`
      : `Unsubscribed: federation:${clusterId}:${capability}`);
    loadProfile();
  } catch (err) {
    fedMsg(`${action} failed: ${err.message}`, true);
    btn.disabled = false;
  }
});

loadProfile();
