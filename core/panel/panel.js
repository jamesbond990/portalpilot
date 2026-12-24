/* PortalPilot control panel. Plain JavaScript, no build step. */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const WS_PORT = document.body.dataset.wsPort;

const state = {
  sites: [], statuses: {}, openSites: [], running: {}, disabled: [], manual: false,
  jobs: [], verification: null, view: "overview", liveSite: null,
  jobFilter: "all", jobSearch: "", openJob: null,
  fresh: new Set(), lastStatus: new Map(), firstJobsLoad: true, lastUpdate: 0, connected: null,
};

// ── Helpers ────────────────────────────────────────────────────────────────
function esc(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/'/g, "&#39;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}
const icon = (name, cls = "ic") => `<svg class="${cls}"><use href="#i-${name}"/></svg>`;
const money = (n) => Number(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
function siteName(key) { const s = state.sites.find((x) => x.site === key); return (s && s.display_name) || key; }
function timeOf(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
}
function ago(s) {
  if (s == null) return "";
  if (s < 10) return "just now";
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  return `${Math.floor(s / 3600)} h ago`;
}

async function api(path, body) {
  const options = body === undefined ? { cache: "no-store" }
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  let res;
  try { res = await fetch(path, options); }
  catch (e) { setConnected(false); throw new Error("Can't reach the worker. Is main.py still running?"); }
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) { location.reload(); throw new Error("Access token expired"); }
  setConnected(true);
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

function toast(message, kind = "ok") {
  const el = document.createElement("div");
  el.className = `toast ${kind === "err" ? "err" : ""}`;
  el.innerHTML = `${icon(kind === "err" ? "x" : "check")}<span>${esc(message)}</span>`;
  $("#toasts").append(el);
  setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 260); }, kind === "err" ? 6000 : 3200);
}

async function withBusy(button, fn) {
  button?.classList.add("busy");
  try { return await fn(); } finally { button?.classList.remove("busy"); }
}

// ── Worker connection ──────────────────────────────────────────────────────
function setConnected(ok) {
  if (state.connected === ok) return;
  state.connected = ok;
  const w = $("#worker");
  w.classList.toggle("ok", ok);
  w.classList.toggle("down", !ok);
  $("#workerTitle").textContent = ok ? "Worker running" : "Can't reach the worker";
  renderWorkerSub();
}
function renderWorkerSub() {
  if (!state.connected) { $("#workerSub").textContent = "Start it with python main.py"; return; }
  const signedIn = Object.values(state.statuses).filter((s) => s.status === "logged_in").length;
  const runningNow = Object.keys(state.running).length;
  $("#workerSub").textContent = runningNow ? `Working on ${runningNow} portal${runningNow > 1 ? "s" : ""}`
    : `${signedIn} of ${state.sites.filter((s) => s.is_active).length} portals signed in`;
}

// ── Views ──────────────────────────────────────────────────────────────────
function showView(view) {
  if (!["overview", "jobs", "portals", "settings"].includes(view)) view = "overview";
  state.view = view;
  for (const sec of $$(".view")) sec.hidden = sec.dataset.view !== view;
  for (const a of $$(".nav a")) a.classList.toggle("on", a.dataset.view === view);
  if (view === "jobs") renderBoard($("#boardFull"), filteredJobs(), true);
  if (view === "portals") renderPortals();
}
window.addEventListener("hashchange", () => showView(location.hash.slice(1)));

// ── Portal state ───────────────────────────────────────────────────────────
function portalState(site) {
  const key = site.site, st = state.statuses[key], run = state.running[key];
  if (!site.is_active) return { cls: "off", text: "Inactive" };
  if (!site.has_module) return { cls: "off", text: "Not automated yet" };
  if (state.disabled.includes(key)) return { cls: "off", text: "Paused" };
  if (!state.openSites.includes(key)) return { cls: "off", text: "Not running" };
  if (state.verification && state.verification.site === key) return { cls: "busy", text: "Needs a code" };
  if (st?.status === "logging_in" || run?.what === "login") return { cls: "busy", text: "Signing in" };
  if (st?.status === "logged_in") return { cls: "in", text: "Signed in" };
  if (st?.status === "logged_out") return { cls: "out", text: "Signed out" };
  return { cls: "off", text: "Not checked yet" };
}

async function loadSites() {
  const [sites, disabled] = await Promise.all([api("/api/sites"), api("/api/disabled-sites")]);
  state.sites = sites;
  state.disabled = disabled.disabled || [];
  if (!state.liveSite || !sites.some((s) => s.site === state.liveSite)) {
    const first = sites.find((s) => s.has_module && s.is_active);
    if (first) connectLive(first.site);
  }
  renderSites();
}

async function loadStatus() {
  try {
    const data = await api("/api/login-status");
    state.statuses = data.statuses || {};
    state.openSites = data.open_sites || [];
    state.running = data.running || {};
    renderSites();
  } catch (e) { /* shown by the worker badge */ }
}

function renderSites() {
  $("#navPortals").textContent = state.sites.length || "";
  renderWorkerSub();
  renderLiveSites();
  renderStrip();
  renderLoggedOut();
  if (state.view === "portals") renderPortals();
  fillJobSites();
}

function renderStrip() {
  const chips = state.sites.map((s) => {
    const p = portalState(s);
    return `<a class="pchip" href="#portals"><span class="sdot ${p.cls}"></span>${esc(s.display_name || s.site)} <small>${esc(p.text)}</small></a>`;
  }).join("");
  $("#portalStrip").innerHTML = chips + `<button class="pchip add btn ghost" data-open="portal">${icon("plus")}Add portal</button>`;
}

function renderLoggedOut() {
  const out = state.sites.filter((s) => portalState(s).cls === "out");
  const el = $("#loggedOut");
  el.hidden = !out.length;
  if (!out.length) return;
  el.innerHTML = `<b>Signed out:</b>` + out.map((s) =>
    `<span>${esc(s.display_name || s.site)}</span><button class="btn sm" data-login="${esc(s.site)}">${icon("login")}Sign in now</button>`).join("");
}

function renderPortals() {
  const list = $("#portalList");
  if (!state.sites.length) {
    list.innerHTML = `<div class="panel portal-empty"><h2>No portals yet</h2>
      <p>Add the first portal the worker should sign in to. You'll need its address and an operator login.</p>
      <button class="btn primary" data-open="portal">${icon("plus")}Add portal</button></div>`;
    return;
  }
  const allCaps = [["create_account", "Create"], ["credit", "Credit"], ["debit", "Debit"], ["reset_password", "Reset"], ["get_balance", "Balance"], ["get_account_balance", "Lookup"]];
  list.innerHTML = state.sites.map((s) => {
    const p = portalState(s), run = state.running[s.site], key = esc(s.site);
    const st = state.statuses[s.site];
    const paused = state.disabled.includes(s.site);
    let detail = "";
    if (run) detail = `<span class="running">Running: ${esc(run.what)}, ${run.seconds}s${run.cancelling ? ", stopping…" : ""}</span>`;
    else if (st?.status === "logged_out" && st.detail) detail = `<span>${esc(st.detail)}</span>`;
    else if (st?.checked_ago != null && p.cls === "in") detail = `<span>Checked ${ago(st.checked_ago)}</span>`;
    const caps = s.has_module
      ? allCaps.map(([fn, label]) => s.actions.includes(fn)
          ? `<span class="cap">${icon("check")}${label}</span>` : `<span class="cap missing">${label}</span>`).join("")
        + (s.module_error ? `<span class="note warn">Module error: ${esc(s.module_error)}</span>` : "")
      : `<span class="note warn">No automation module yet. Jobs for this portal need <code>sites/${key}.py</code>.</span>`;
    const canLogin = state.openSites.includes(s.site) && p.cls !== "in" && p.cls !== "busy";
    return `<article class="panel portal ${paused ? "paused" : ""}">
      <div>
        <h2><span class="sdot ${p.cls}"></span>${esc(s.display_name || s.site)}</h2>
        <div class="addr">${esc(s.url)}</div><div class="who">Signs in as <b>${esc(s.admin_username)}</b></div>
        <div class="state"><span class="badge ${p.cls}">${esc(p.text)}</span>${detail}</div>
      </div>
      <div class="portal-actions">
        ${run ? `<button class="btn sm danger" data-cancel="${key}" ${run.cancelling ? "disabled" : ""}>${icon("x")}Cancel</button>` : ""}
        ${canLogin ? `<button class="btn sm" data-login="${key}">${icon("login")}Sign in now</button>` : ""}
        ${s.has_module && s.is_active ? `<button class="btn sm ghost" data-pause="${key}" data-paused="${paused}">${icon(paused ? "play" : "pause")}${paused ? "Resume" : "Pause"}</button>` : ""}
        <button class="btn sm ghost" data-edit="${key}">${icon("edit")}Edit</button>
      </div>
      <div class="caps">${caps}</div>
    </article>`;
  }).join("") + `<button class="add-tile" data-open="portal">${icon("plus")}Add portal</button>`;
}

// ── Jobs: the departures board ─────────────────────────────────────────────
function jobStatus(j) {
  if (j.status === "pending") return { text: "QUEUED", cls: "st-queued" };
  if (j.status === "in_progress") {
    if (state.verification && state.verification.site === j.site) return { text: "CODE NEEDED", cls: "st-code", waiting: true };
    return { text: "RUNNING", cls: "st-run" };
  }
  if (j.status === "done") return { text: "DONE", cls: "st-done" };
  return { text: "REVIEW", cls: "st-review" };
}
function jobWhat(j) {
  const amt = j.amount != null ? ` <span class="amt">${money(j.amount)}</span>` : "";
  const who = j.username ? ` ${esc(j.username)}` : "";
  const verbs = { credit: "Credit", debit: "Debit", create: "Create", reset: "Reset password", balance: "Operator balance" };
  return `${verbs[j.action] || esc(j.action)}${amt}${who}`;
}
function jobLine(j) {
  if (j.status === "done") return j.result_text || "";
  if (j.status === "needs_review") return j.error_text || "";
  return "";
}

function filteredJobs() {
  const q = state.jobSearch.trim().toLowerCase();
  return state.jobs.filter((j) => {
    if (state.jobFilter === "active" && !["pending", "in_progress"].includes(j.status)) return false;
    if (state.jobFilter === "done" && j.status !== "done") return false;
    if (state.jobFilter === "needs_review" && j.status !== "needs_review") return false;
    if (!q) return true;
    return [j.action, j.username, j.result_text, j.error_text, siteName(j.site), String(j.id)].join(" ").toLowerCase().includes(q);
  });
}

function flapHTML(text, cls, animate) {
  return `<span class="flap ${cls} ${animate ? "go" : ""}" aria-label="${esc(text)}">` +
    [...text].map((c, i) => `<b style="--i:${i}">${c === " " ? "&nbsp;" : esc(c)}</b>`).join("") + `</span>`;
}

function detailHTML(j) {
  const rows = [];
  if (j.balance_before != null && j.balance_after != null) {
    const ok = j.status === "done";
    rows.push(`<dt>Balance</dt><dd>${money(j.balance_before)} → ${money(j.balance_after)} ${ok ? `<span class="verified">${icon("check")}verified</span>` : ""}</dd>`);
  }
  rows.push(`<dt>Portal</dt><dd>${esc(siteName(j.site))}</dd>`);
  rows.push(`<dt>Queued</dt><dd>${esc(new Date(j.created_at).toLocaleString())}</dd>`);
  if (j.updated_at && j.status !== "pending") rows.push(`<dt>Updated</dt><dd>${esc(new Date(j.updated_at).toLocaleString())}</dd>`);
  const msg = jobLine(j);
  const msgHTML = msg ? `<div class="msg ${j.status === "needs_review" ? "err" : ""}">${esc(msg)}</div>`
    : `<div class="msg">${j.status === "pending" ? "Waiting for the worker to pick it up." : "The worker is on it now."}</div>`;
  return `<div><div class="inner">${msgHTML}<dl>${rows.join("")}</dl></div></div>`;
}

function renderBoard(board, jobs, full) {
  board.classList.toggle("full", full);
  if (!jobs.length) {
    const filtered = full && (state.jobFilter !== "all" || state.jobSearch);
    board.innerHTML = filtered
      ? `<div class="board-empty"><b>No jobs match</b>Try another filter or clear the search.</div>`
      : `<div class="board-empty"><b>No jobs yet</b>Queue one with the button above, or insert a row into automation_jobs.</div>`;
    return;
  }
  const head = full
    ? `<div class="brow head" role="row"><span>JOB</span><span class="b-time">TIME</span><span class="b-portal">PORTAL</span><span>WHAT</span><span style="justify-self:end">STATUS</span></div>`
    : `<div class="brow head" role="row"><span>JOB</span><span class="b-time">TIME</span><span>WHAT</span><span style="justify-self:end">STATUS</span></div>`;
  if (!board.querySelector(".brow.head") || board.dataset.full !== String(full)) { board.innerHTML = head; board.dataset.full = String(full); }
  const existing = new Map($$(".brow[data-id]", board).map((el) => [el.dataset.id, el]));
  let anchor = board.querySelector(".brow.head");
  for (const j of jobs) {
    const id = String(j.id);
    const st = jobStatus(j);
    let row = existing.get(id);
    const isNew = !row;
    if (isNew) {
      row = document.createElement("div");
      row.className = "brow" + (state.firstJobsLoad ? "" : " enter");
      row.dataset.id = id;
      row.setAttribute("role", "row");
      row.tabIndex = 0;
      row._detail = document.createElement("div");
      row._detail.className = "bdetail";
    }
    existing.delete(id);
    const line = jobLine(j);
    const what = `<span class="b-what">${jobWhat(j)}${line && !full ? `<small>${esc(line)}</small>` : ""}${line && full ? `<small>${esc(line)}</small>` : ""}</span>`;
    const sig = `${st.text}|${line}|${state.fresh.has(id)}`;
    if (row.dataset.sig !== sig) {
      const animate = row.dataset.st !== undefined && row.dataset.st !== st.text;
      row.innerHTML = `<span class="b-no">${id}</span><span class="b-time">${timeOf(j.created_at)}</span>` +
        (full ? `<span class="b-portal">${esc(siteName(j.site))}</span>` : "") + what + flapHTML(st.text, st.cls, animate || (isNew && !state.firstJobsLoad));
      row.dataset.sig = sig;
      row.dataset.st = st.text;
    }
    row.classList.toggle("fresh", state.fresh.has(id));
    row.classList.toggle("waiting", !!st.waiting);
    const open = state.openJob === id;
    row.setAttribute("aria-expanded", String(open));
    if (open) row._detail.innerHTML = detailHTML(j);
    // keep DOM order = job order
    if (anchor.nextSibling !== row) anchor.after(row);
    if (row.nextSibling !== row._detail) row.after(row._detail);
    requestAnimationFrame(() => row._detail.classList.toggle("open", open));
    anchor = row._detail;
  }
  for (const [, el] of existing) { el._detail?.remove(); el.remove(); }
}

function renderJobs() {
  const counts = { all: state.jobs.length, active: 0, done: 0, needs_review: 0 };
  for (const j of state.jobs) {
    if (j.status === "pending" || j.status === "in_progress") counts.active++;
    else counts[j.status] = (counts[j.status] || 0) + 1;
  }
  for (const b of $$("#jobFilter button")) b.querySelector("span").textContent = counts[b.dataset.filter] || "";
  const nav = $("#navJobs");
  nav.textContent = counts.needs_review || counts.active || "";
  nav.classList.toggle("warn", !!counts.needs_review);
  nav.title = counts.needs_review ? `${counts.needs_review} job${counts.needs_review > 1 ? "s" : ""} to review` : "";
  renderBoard($("#boardMini"), state.jobs.slice(0, 7), false);
  if (state.view === "jobs") renderBoard($("#boardFull"), filteredJobs(), true);
  const active = counts.active;
  $("#overviewSub").textContent = active ? `${active} job${active > 1 ? "s" : ""} in the queue right now.`
    : counts.needs_review ? `Queue is clear. ${counts.needs_review} job${counts.needs_review > 1 ? "s need" : " needs"} your review.`
    : "Queue is clear. New jobs are picked up within a few seconds.";
}

async function loadJobs() {
  try {
    const data = await api("/api/jobs");
    for (const j of data.jobs) {
      const id = String(j.id), prev = state.lastStatus.get(id);
      if (!state.firstJobsLoad && prev !== j.status) state.fresh.add(id);
      state.lastStatus.set(id, j.status);
    }
    state.jobs = data.jobs;
    state.lastUpdate = Date.now();
    renderJobs();
    state.firstJobsLoad = false;
  } catch (e) { /* worker badge shows it */ }
}

function onBoardClick(e) {
  const row = e.target.closest(".brow[data-id]");
  if (!row) return;
  const id = row.dataset.id;
  state.fresh.delete(id);
  state.openJob = state.openJob === id ? null : id;
  renderJobs();
}
for (const board of [$("#boardMini"), $("#boardFull")]) {
  board.addEventListener("click", onBoardClick);
  board.addEventListener("keydown", (e) => { if ((e.key === "Enter" || e.key === " ") && e.target.matches(".brow[data-id]")) { e.preventDefault(); onBoardClick(e); } });
  board.addEventListener("mouseover", (e) => {
    const row = e.target.closest(".brow.fresh");
    if (row) { clearTimeout(row._seen); row._seen = setTimeout(() => { state.fresh.delete(row.dataset.id); row.classList.remove("fresh"); row.dataset.sig = ""; }, 700); }
  });
  board.addEventListener("mouseout", (e) => { const row = e.target.closest(".brow"); if (row) clearTimeout(row._seen); });
}
$("#jobFilter").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  state.jobFilter = b.dataset.filter;
  for (const x of $$("#jobFilter button")) x.classList.toggle("on", x === b);
  renderBoard($("#boardFull"), filteredJobs(), true);
});
$("#jobSearch").addEventListener("input", (e) => { state.jobSearch = e.target.value; renderBoard($("#boardFull"), filteredJobs(), true); });
setInterval(() => {
  if (!state.lastUpdate) return;
  const s = Math.round((Date.now() - state.lastUpdate) / 1000);
  $("#boardClock").textContent = s < 5 ? "Live" : `Updated ${s}s ago`;
}, 1000);

// ── Verification slip ──────────────────────────────────────────────────────
let slipShown = null;
function beep() {
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const osc = ctx.createOscillator(), gain = ctx.createGain();
    osc.connect(gain); gain.connect(ctx.destination);
    osc.frequency.value = 880; gain.gain.value = 0.12;
    osc.start(); setTimeout(() => { osc.stop(); ctx.close(); }, 260);
  } catch (e) { /* the browser may block sound until the page has been clicked */ }
}
function renderSlip(req) {
  const prev = state.verification;
  state.verification = req;
  const slip = $("#slip");
  document.title = req ? `Code needed for ${siteName(req.site)} – PortalPilot` : "PortalPilot";
  if (!req) { slip.hidden = true; slipShown = null; if (prev) { renderJobs(); renderSites(); } return; }
  const key = `${req.id}|${req.image_version}`;
  if (slip.hidden) slip.hidden = false;
  if (key !== slipShown) {
    const isNew = !slipShown || slipShown.split("|")[0] !== String(req.id);
    slipShown = key;
    $("#slipTitle").textContent = `${siteName(req.site)} needs a verification code`;
    $("#slipImg").src = `data:image/png;base64,${req.image_png_base64}`;
    $("#slipInput").value = "";
    if (isNew) { $("#slipInput").focus({ preventScroll: true }); beep(); renderJobs(); renderSites(); }
  }
  const retry = req.attempt > 1 ? "The portal didn't accept the last code. " : "";
  $("#slipNote").textContent = req.status === "refresh" ? "Getting a new picture…"
    : `${retry}Type the characters you see${req.hint ? ` (${req.hint})` : ""}. ${req.seconds_left}s left.`;
  $("#slipBar").style.width = `${Math.max(0, Math.min(100, (req.seconds_left / 120) * 100))}%`;
}
async function loadVerification() {
  try { const data = await api("/api/verification"); renderSlip((data.requests || [])[0] || null); } catch (e) { /* */ }
}
$("#slipForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const req = state.verification; if (!req) return;
  const answer = $("#slipInput").value.trim();
  if (!answer) { $("#slipInput").focus(); return; }
  await withBusy(e.submitter, async () => {
    try { await api(`/api/verification/${req.id}/answer`, { answer }); $("#slipNote").textContent = "Sent. Signing in…"; toast("Code sent to the portal"); }
    catch (err) { toast(err.message, "err"); }
  });
  loadVerification();
});
$("#slipRefresh").addEventListener("click", async (e) => {
  const req = state.verification; if (!req) return;
  await withBusy(e.currentTarget, async () => {
    try { await api(`/api/verification/${req.id}/refresh`, {}); } catch (err) { toast(err.message, "err"); }
  });
  loadVerification();
});

// ── Live view ──────────────────────────────────────────────────────────────
let ws = null, lastBlobUrl = null;
function renderLiveSites() {
  const live = state.sites.filter((s) => s.has_module && s.is_active);
  $("#liveSites").innerHTML = live.map((s) => {
    const p = portalState(s);
    return `<button role="tab" data-live="${esc(s.site)}" class="${s.site === state.liveSite ? "on" : ""}" aria-selected="${s.site === state.liveSite}"><span class="dot ${p.cls}"></span>${esc(s.display_name || s.site)}</button>`;
  }).join("") || `<span class="muted" style="padding:4px 8px">No portal tabs open</span>`;
}
function connectLive(siteKey) {
  state.liveSite = siteKey;
  renderLiveSites();
  if (ws) { ws.onclose = null; try { ws.close(); } catch (e) {} }
  const screen = $("#screen");
  screen.classList.remove("has-frame");
  $("#liveUrl").textContent = "connecting…";
  $("#liveConn").className = "conn";
  $("#liveConn").textContent = "";
  ws = new WebSocket(`ws://${location.hostname}:${WS_PORT}/`);
  ws.binaryType = "arraybuffer";
  ws.onopen = () => ws.send(JSON.stringify({ action: "watch", site: siteKey }));
  ws.onmessage = (evt) => {
    if (typeof evt.data === "string") {
      const msg = JSON.parse(evt.data);
      if (msg.type === "error") { $("#liveUrl").textContent = "This portal's tab isn't open"; }
      return;
    }
    const buf = new Uint8Array(evt.data);
    const metaLen = new DataView(buf.buffer).getUint32(0, false);
    const meta = JSON.parse(new TextDecoder().decode(buf.slice(4, 4 + metaLen)));
    if (lastBlobUrl) URL.revokeObjectURL(lastBlobUrl);
    lastBlobUrl = URL.createObjectURL(new Blob([buf.slice(4 + metaLen)], { type: "image/jpeg" }));
    $("#frame").src = lastBlobUrl;
    screen.classList.add("has-frame");
    $("#liveUrl").textContent = meta.url || "";
    $("#liveConn").className = "conn on";
    $("#liveConn").textContent = "Live";
  };
  ws.onclose = () => {
    $("#liveConn").className = "conn";
    $("#liveConn").textContent = "Reconnecting";
    setTimeout(() => { if (state.liveSite === siteKey) connectLive(siteKey); }, 3000);
  };
}
function sendInput(event) { if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ action: "input", ...event })); }
$("#liveSites").addEventListener("click", (e) => { const b = e.target.closest("[data-live]"); if (b && b.dataset.live !== state.liveSite) connectLive(b.dataset.live); });
$("#screen").addEventListener("click", (e) => {
  const img = $("#frame");
  if (!$("#screen").classList.contains("has-frame")) return;
  // the frame is letterboxed (object-fit: contain, top): map the click onto the image itself
  const box = img.getBoundingClientRect();
  const scale = Math.min(box.width / img.naturalWidth, box.height / img.naturalHeight);
  const w = img.naturalWidth * scale, h = img.naturalHeight * scale;
  const left = box.left + (box.width - w) / 2, top = box.top;
  const x = (e.clientX - left) / w, y = (e.clientY - top) / h;
  if (x < 0 || x > 1 || y < 0 || y > 1) return;
  sendInput({ type: "click", x_frac: x, y_frac: y });
  const r = document.createElement("span");
  r.className = "ripple";
  const sb = $("#screen").getBoundingClientRect();
  r.style.left = `${e.clientX - sb.left}px`; r.style.top = `${e.clientY - sb.top}px`;
  $("#screen").append(r);
  setTimeout(() => r.remove(), 600);
});
$("#typeForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const input = $("#typeInput");
  if (input.value) sendInput({ type: "type", text: input.value });
  sendInput({ type: "press", key: "Enter" });
  input.value = "";
});
$("#liveReload").addEventListener("click", () => sendInput({ type: "reload" }));
$("#liveFill").addEventListener("click", async (e) => {
  if (!state.liveSite) return;
  await withBusy(e.currentTarget, async () => {
    try { await api(`/api/autofill/${encodeURIComponent(state.liveSite)}`, {}); toast("Username and password filled in"); }
    catch (err) { toast(err.message, "err"); }
  });
});

// ── Drawer: queue a job / add or edit a portal ─────────────────────────────
let drawerMode = null, editing = null, lastFocus = null;
function openDrawer(mode, siteKey) {
  drawerMode = mode; editing = siteKey || null; lastFocus = document.activeElement;
  $("#jobForm").hidden = mode !== "job";
  $("#portalForm").hidden = mode !== "portal";
  $("#jobError").textContent = ""; $("#portalError").textContent = "";
  if (mode === "job") {
    $("#drawerTitle").textContent = "Queue a job";
    fillJobSites();
    setAction(state.jobAction || "credit");
  } else {
    const s = state.sites.find((x) => x.site === siteKey);
    $("#drawerTitle").textContent = s ? `Edit ${s.display_name || s.site}` : "Add a portal";
    $("#pfName").value = s ? s.display_name || "" : "";
    $("#pfKey").value = s ? s.site : "";
    $("#pfKey").disabled = !!s;
    $("#pfUrl").value = s ? s.url : "";
    $("#pfUser").value = s ? s.admin_username : "";
    $("#pfPass").value = "";
    $("#pfPass").placeholder = s ? "Leave blank to keep the current one" : "";
    $("#pfActive").checked = s ? !!s.is_active : true;
    $("#pfActiveRow").hidden = !s;
    $("#pfRemove").hidden = !s;
    $("#pfExplain").hidden = !!(s && s.has_module);
    $("#pfSubmit").textContent = s ? "Save changes" : "Add portal";
    updateModuleHint();
  }
  $("#scrim").hidden = false;
  $("#drawer").classList.add("open");
  $("#drawer").setAttribute("aria-hidden", "false");
  setTimeout(() => $(mode === "job" ? "#jobUser" : "#pfName").focus(), 60);
}
function closeDrawer() {
  $("#drawer").classList.remove("open");
  $("#drawer").setAttribute("aria-hidden", "true");
  $("#scrim").hidden = true;
  drawerMode = null;
  lastFocus?.focus?.();
}
document.addEventListener("click", (e) => {
  const open = e.target.closest("[data-open]");
  if (open) { e.preventDefault(); openDrawer(open.dataset.open); return; }
  if (e.target.closest("[data-close]") || e.target.closest("#drawerClose") || e.target === $("#scrim")) { closeDrawer(); return; }
  const edit = e.target.closest("[data-edit]");
  if (edit) { openDrawer("portal", edit.dataset.edit); return; }
  const login = e.target.closest("[data-login]");
  if (login) { signIn(login.dataset.login, login); return; }
  const cancel = e.target.closest("[data-cancel]");
  if (cancel) { cancelSite(cancel.dataset.cancel, cancel); return; }
  const pause = e.target.closest("[data-pause]");
  if (pause) { togglePause(pause.dataset.pause, pause.dataset.paused !== "true", pause); return; }
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && drawerMode) { closeDrawer(); return; }
  const typing = e.target.matches("input, select, textarea");
  if (!typing && !drawerMode && (e.key === "n" || e.key === "N") && !e.metaKey && !e.ctrlKey) { e.preventDefault(); openDrawer("job"); }
});

function fillJobSites() {
  const sel = $("#jobSite"), prev = sel.value;
  const usable = state.sites.filter((s) => s.has_module && s.is_active);
  sel.innerHTML = usable.map((s) => `<option value="${esc(s.site)}">${esc(s.display_name || s.site)}</option>`).join("")
    || `<option value="">Add an automated portal first</option>`;
  if (usable.some((s) => s.site === prev)) sel.value = prev;
}
const ACTION_HINTS = {
  credit: "Adds credit to the account. The worker checks the balance before and after.",
  debit: "Deducts credit from the account. The worker checks the balance before and after.",
  create: "Creates a new account in the portal with this username and password.",
  reset: "Sets a new password for the account.",
  balance: "Reads your own operator balance from the portal.",
};
function setAction(action) {
  state.jobAction = action;
  for (const b of $$("#jobAction button")) b.classList.toggle("on", b.dataset.action === action);
  $("#jobHint").textContent = ACTION_HINTS[action];
  $('[data-for="username"]').hidden = action === "balance";
  $('[data-for="amount"]').hidden = !["credit", "debit"].includes(action);
  $('[data-for="password"]').hidden = !["create", "reset"].includes(action);
}
$("#jobAction").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) setAction(b.dataset.action); });
$("#jobForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = { site: $("#jobSite").value, action: state.jobAction, username: $("#jobUser").value.trim(),
                 amount: $("#jobAmount").value.trim(), password: $("#jobPassword").value };
  await withBusy(e.submitter, async () => {
    try {
      const data = await api("/api/jobs", body);
      closeDrawer();
      $("#jobPassword").value = "";
      toast(`Job ${data.id} queued`);
      await loadJobs();
      state.fresh.add(String(data.id)); renderJobs();
    } catch (err) { $("#jobError").textContent = err.message; }
  });
});

function slugify(name) {
  let key = name.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  if (key && !/^[a-z]/.test(key)) key = `portal_${key}`;
  return key.slice(0, 40);
}
let keyTouched = false;
$("#pfName").addEventListener("input", () => { if (!editing && !keyTouched) $("#pfKey").value = slugify($("#pfName").value); updateModuleHint(); });
$("#pfKey").addEventListener("input", () => { keyTouched = true; updateModuleHint(); });
function updateModuleHint() { $("#pfModule").textContent = `sites/${$("#pfKey").value || "…"}.py`; }
$("#portalForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = { display_name: $("#pfName").value.trim(), url: $("#pfUrl").value.trim(),
                 admin_username: $("#pfUser").value.trim(), admin_password: $("#pfPass").value };
  await withBusy(e.submitter, async () => {
    try {
      if (editing) {
        await api(`/api/sites/${encodeURIComponent(editing)}`, { ...body, is_active: $("#pfActive").checked });
        toast("Portal saved");
      } else {
        const data = await api("/api/sites", { ...body, site: $("#pfKey").value.trim() });
        toast(data.has_module ? `${body.display_name} added and its tab is open` : `${body.display_name} added. It needs sites/${data.site}.py before it can run jobs.`);
      }
      keyTouched = false;
      closeDrawer();
      await loadSites();
    } catch (err) { $("#portalError").textContent = err.message; }
  });
});
$("#pfRemove").addEventListener("click", async (e) => {
  const s = state.sites.find((x) => x.site === editing); if (!s) return;
  if (!confirm(`Remove ${s.display_name || s.site}? Its tab closes and its saved login is deleted. Its jobs stay in the history.`)) return;
  await withBusy(e.currentTarget, async () => {
    try { await api(`/api/sites/${encodeURIComponent(s.site)}/delete`, {}); toast(`${s.display_name || s.site} removed`); closeDrawer(); await loadSites(); }
    catch (err) { $("#portalError").textContent = err.message; }
  });
});

// ── Portal actions ─────────────────────────────────────────────────────────
async function signIn(key, button) {
  await withBusy(button, async () => {
    try { await api(`/api/login/${encodeURIComponent(key)}`, {}); toast(`Signing in to ${siteName(key)}`); }
    catch (err) { toast(err.message, "err"); }
  });
  loadStatus();
}
async function cancelSite(key, button) {
  const run = state.running[key]; if (!run) return;
  if (!confirm(`Stop "${run.what}" on ${siteName(key)}?\n\nIts tab is reopened and the worker moves on. The job is marked needs review: check the portal to see whether it went through before resubmitting.`)) return;
  await withBusy(button, async () => {
    try { await api(`/api/cancel/${encodeURIComponent(key)}`, {}); toast(`Stopping ${run.what}`); } catch (err) { toast(err.message, "err"); }
  });
  loadStatus();
}
async function togglePause(key, pause, button) {
  await withBusy(button, async () => {
    try {
      await api(`/api/site-enabled/${encodeURIComponent(key)}`, { enabled: !pause });
      state.disabled = pause ? [...new Set([...state.disabled, key])] : state.disabled.filter((s) => s !== key);
      toast(pause ? `${siteName(key)} paused. Its tab is closed.` : `${siteName(key)} resumed`);
      if (!pause && key === state.liveSite) connectLive(key);
    } catch (err) { toast(err.message, "err"); }
  });
  loadStatus();
}

// ── Settings ───────────────────────────────────────────────────────────────
let bootId = null;
async function loadSettings() {
  const [d, m] = await Promise.all([api("/api/instance-settings"), api("/api/manual-mode")]);
  bootId = d.boot_id;
  $("#instanceRunning").textContent = `Running now on database ${d.running.database}, live view port ${d.running.ws_port}, control panel port ${d.running.control_panel_port}. Saving restarts the worker after any running job finishes.`;
  $("#isDb").value = d.database_url || "";
  $("#isWs").value = d.ws_port;
  $("#isCp").value = d.control_panel_port;
  $("#manualMode").checked = !!m.enabled;
}
$("#manualMode").addEventListener("change", async (e) => {
  try { await api("/api/manual-mode", { enabled: e.target.checked }); toast(e.target.checked ? "Manual login mode on" : "Manual login mode off"); }
  catch (err) { e.target.checked = !e.target.checked; toast(err.message, "err"); }
});
$("#instanceForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const note = $("#instanceNote");
  note.classList.remove("err"); note.textContent = "Checking the database…";
  await withBusy(e.submitter, async () => {
    try {
      const data = await api("/api/instance-settings", { database_url: $("#isDb").value.trim(), ws_port: $("#isWs").value, control_panel_port: $("#isCp").value });
      const target = `${location.protocol}//${location.hostname}:${data.control_panel_port}/`;
      note.textContent = "Saved. Restarting; this page reconnects by itself…";
      waitForRestart(target, Date.now());
    } catch (err) { note.textContent = err.message; note.classList.add("err"); }
  });
});
function waitForRestart(target, started) {
  setTimeout(async function poll() {
    try {
      const d = await (await fetch(target + "api/boot-id", { cache: "no-store" })).json();
      if (d.boot_id && d.boot_id !== bootId) { location.href = target + location.hash; return; }
    } catch (e) { /* not up yet */ }
    if (Date.now() - started > 180000) { $("#instanceNote").textContent = `Not back after 3 minutes. Check the terminal (expected at ${target}).`; $("#instanceNote").classList.add("err"); return; }
    setTimeout(poll, 2000);
  }, 3000);
}

// ── Start ──────────────────────────────────────────────────────────────────
showView(location.hash.slice(1) || "overview");
loadSites().then(loadStatus).catch((e) => toast(e.message, "err"));
loadJobs(); loadVerification(); loadSettings().catch(() => {});
setInterval(loadStatus, 3000);
setInterval(loadJobs, 3000);
setInterval(loadVerification, 2000);
setInterval(() => loadSites().catch(() => {}), 15000);
