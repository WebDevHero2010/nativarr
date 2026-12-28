"use strict";
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const gb = (b) => (b >= 1e12 ? (b / 1e12).toFixed(2) + " TB" : b >= 1e9 ? (b / 1e9).toFixed(1) + " GB" : (b / 1e6).toFixed(0) + " MB");
// Friendly names for ffmpeg's codec and container names (kept in step with probe.py).
const CODEC = { h264: "H.264", hevc: "HEVC", av1: "AV1", vp9: "VP9", vp8: "VP8", mpeg4: "MPEG-4", mpeg2video: "MPEG-2",
  vc1: "VC-1", msmpeg4v3: "DivX 3", wmv3: "WMV 9", aac: "AAC", ac3: "AC3", eac3: "E-AC3", dts: "DTS", truehd: "TrueHD",
  flac: "FLAC", opus: "Opus", mp3: "MP3", mp2: "MP2", vorbis: "Vorbis", alac: "ALAC", pcm_s16le: "PCM", pcm_s24le: "PCM",
  subrip: "SRT", hdmv_pgs_subtitle: "PGS", dvd_subtitle: "VobSub", ass: "ASS", ssa: "SSA", mov_text: "MP4 text", webvtt: "WebVTT" };
const codecName = (c) => CODEC[c] || (c || "?").toUpperCase();
const CONTAINER = { "matroska,webm": "MKV", "mov,mp4,m4a,3gp,3g2,mj2": "MP4", avi: "AVI", mpegts: "MPEG-TS", asf: "WMV" };
const containerName = (c) => CONTAINER[c] || (c || "?").split(",")[0].toUpperCase();
const HDR = { hdr10: "HDR10", hlg: "HLG", dolby_vision: "Dolby Vision" };
const STATUS_LABEL = { ok: "Direct play", warning: "Warning", transcode: "Transcode", error: "Unreadable" };

async function api(path, opts = {}) {
  const init = { ...opts, headers: { "Content-Type": "application/json" } };
  if (opts.body && typeof opts.body !== "string") init.body = JSON.stringify(opts.body);
  const r = await fetch(path, init);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || data.error || `Request failed (${r.status})`);
  return data;
}
function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(toast.timer); toast.timer = setTimeout(() => t.classList.remove("show"), 3500);
}
async function run(fn) { try { await fn(); } catch (e) { toast(e.message); } }

// ------------------------------------------------------------------ tabs
let current = "overview";
function show(tab) {
  current = tab;
  $$("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  $$(".tab").forEach((s) => s.classList.toggle("active", s.id === tab));
  ({ overview: loadOverview, library: loadFiles, rename: loadRenames, convert: () => { loadJobs(); loadWorkers(); }, review: loadReview, playback: loadPlayback, settings: loadSettings })[tab]?.();
  history.replaceState(null, "", "#" + tab);
}
$$("#tabs button").forEach((b) => b.addEventListener("click", () => show(b.dataset.tab)));
document.addEventListener("click", (e) => { const g = e.target.closest("[data-goto]"); if (g) { e.preventDefault(); show(g.dataset.goto); } });

// ------------------------------------------------------------------ status & scan progress
const num = (n) => Number(n || 0).toLocaleString();
function duration(sec) {
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return `${sec} sec`;
  const m = Math.round(sec / 60);
  if (m < 60) return `${m} min`;
  const h = Math.floor(m / 60), r = m % 60;
  return r ? `${h} h ${r} min` : `${h} h`;
}
let plexOn = false;
let lastScanRunning = false, lastSummaryAt = 0, pollTimer;
const PHASES = ["listing", "checking", "finishing"];

function renderScan(sc, now) {
  const card = $("#scan-card"), bar = $("#topbar");
  card.classList.toggle("hidden", !sc.running);
  bar.classList.toggle("hidden", !sc.running);
  $("#scan-btn").disabled = $("#full-scan-btn").disabled = sc.running;
  if (!sc.running) return "";

  const phase = sc.phase || "listing";
  $$(".steps li").forEach((li) => {
    const i = PHASES.indexOf(li.dataset.step), cur = PHASES.indexOf(phase);
    li.classList.toggle("active", i === cur);
    li.classList.toggle("done", i < cur);
  });
  const fill = $("#scan-fill"), bigbar = fill.parentElement;
  const determinate = phase === "checking" && sc.total > 0;
  const pct = determinate ? Math.min(100, (sc.done / sc.total) * 100) : 0;
  bigbar.classList.toggle("indeterminate", !determinate);
  bar.classList.toggle("indeterminate", !determinate);
  fill.style.width = determinate ? pct.toFixed(1) + "%" : "";
  $("#topbar > div").style.width = determinate ? pct.toFixed(1) + "%" : "";

  const elapsed = now - (sc.started_at || now);
  $("#scan-elapsed").textContent = duration(elapsed);
  $("#scan-stop").disabled = !!sc.stopping;
  $("#scan-stop").textContent = sc.stopping ? "Stopping…" : "Stop scan";

  let label;
  if (phase === "listing") {
    $("#scan-title").textContent = sc.stopping ? "Stopping scan…" : "Finding your video files";
    $("#scan-pct").textContent = num(sc.found);
    $("#scan-count").textContent = "video files found so far";
    $("#scan-rate").textContent = "—"; $("#scan-eta").textContent = "Working it out…";
    $("#scan-current").textContent = sc.current ? "📁 " + sc.current : "";
    label = `Finding files · ${num(sc.found)}`;
  } else if (phase === "checking") {
    $("#scan-title").textContent = sc.stopping ? "Stopping scan…" : "Checking each file";
    $("#scan-pct").textContent = sc.total ? Math.floor(pct) + "%" : "100%";
    $("#scan-count").textContent = sc.total
      ? `${num(sc.done)} of ${num(sc.total)} new or changed files checked` + (sc.found > sc.total ? ` · ${num(sc.found - sc.total)} unchanged, skipped` : "")
      : "Everything is up to date";
    const secs = now - (sc.phase_started_at || now);
    const rate = secs > 5 && sc.done ? sc.done / secs : 0;
    $("#scan-rate").textContent = rate ? (rate >= 1 ? `${rate.toFixed(1)} files/sec` : `${Math.round(rate * 60)} files/min`) : "Measuring…";
    $("#scan-eta").textContent = rate ? "About " + duration((sc.total - sc.done) / rate) : "Measuring…";
    $("#scan-current").textContent = sc.current ? "🎬 " + sc.current : "";
    label = `Scanning ${Math.floor(pct)}%`;
  } else {
    $("#scan-title").textContent = "Almost done";
    $("#scan-pct").textContent = "";
    $("#scan-count").textContent = "Updating the report…";
    $("#scan-eta").textContent = "Under a minute"; $("#scan-current").textContent = "";
    label = "Finishing scan";
  }
  return label;
}

function showUnreadable() {
  $("#f-status").value = "error"; $("#f-cand").checked = false; $("#f-q").value = ""; issueFilter = ""; page = 0; show("library");
}
function renderScanDone(sc, now) {
  const r = sc.last_result, box = $("#scan-done");
  const recent = sc.finished_at && now - sc.finished_at < 3600;
  if (!r || !recent || sc.running || box.dataset.dismissed === String(sc.finished_at)) { box.classList.add("hidden"); return; }
  box.dataset.finished = String(sc.finished_at);
  const parts = [r.stopped ? `Scan stopped after checking ${num(r.checked)} of ${num(r.to_check)} files.` : `Scan finished in ${duration(r.seconds)}: checked ${num(r.checked)} new or changed file${r.checked === 1 ? "" : "s"}.`];
  if (r.removed) parts.push(`${num(r.removed)} deleted file${r.removed === 1 ? "" : "s"} removed from the list.`);
  if (r.unreadable) parts.push(`${num(r.unreadable)} file${r.unreadable === 1 ? "" : "s"} couldn't be read.`);
  if (r.stopped) parts.push("Scan again to pick up where it left off.");
  $("#scan-done-text").innerHTML = esc(parts.join(" ")) + (r.unreadable ? ' <a href="#" id="show-unreadable">Show them</a>' : "");
  $("#show-unreadable")?.addEventListener("click", (e) => { e.preventDefault(); showUnreadable(); });
  box.classList.remove("hidden");
}

async function pollStatus() {
  clearTimeout(pollTimer);
  let scanning = false;
  try {
    const s = await api("/api/status");
    const now = s.now || Date.now() / 1000;
    scanning = s.scan.running;
    const parts = [];
    const scanLabel = renderScan(s.scan, now);
    renderScanDone(s.scan, now);
    if (s.worker.status === "running") parts.push("Converting " + (s.worker.detail || ""));
    else if (s.worker.status === "waiting" && s.worker.detail) parts.push(s.worker.detail);
    if (s.scan.last_error) parts.push("⚠ " + s.scan.last_error);
    $("#activity").innerHTML = (scanLabel ? `<span class="live"><span class="dot"></span>${esc(scanLabel)}</span>` : "")
      + (parts.length ? `<span class="muted">${scanLabel ? " · " : ""}${esc(parts.join(" · "))}</span>` : "");
    plexOn = !!s.plex;
    const rb = $("#review-badge");
    rb.textContent = s.review || ""; rb.classList.toggle("hidden", !s.review);
    $("#review-card").classList.toggle("hidden", !s.review);
    $("#review-card-title").textContent = s.review === 1 ? "1 conversion needs your review" : `${s.review} conversions need your review`;
    $("#review-card-text").textContent = "The picture check wasn't sure, so the original was kept for now. See the grades and screenshots, watch it in VLC, and decide.";
    if (current === "review" && s.review !== loadReview.count) loadReview();
    const alertBadge = $("#alert-badge");
    alertBadge.textContent = s.transcode_alerts || ""; alertBadge.classList.toggle("hidden", !s.transcode_alerts);
    if (current === "overview" && s.transcode_alerts !== loadAlerts.count) loadAlerts();
    if (current === "overview" && plexOn && Date.now() - (loadPlexActivity.at || 0) > 5000) loadPlexActivity();
    $("#profile-name").textContent = s.profile;
    $("#version").textContent = "Nativarr " + s.version; window.NATIVARR_VERSION = "v" + s.version;
    const u = s.update || {}, badge = $("#ver-badge");
    badge.classList.toggle("update", !!u.available);
    badge.textContent = u.available ? `Update available: v${u.latest}` : `v${s.version}`;
    badge.href = u.available ? `${u.url}#updating` : u.url;
    badge.title = u.available ? `You have v${s.version}. Click for how to update.` : (u.checked_at ? "You have the latest version" : "Nativarr version");
    $("#setup-hint").classList.toggle("hidden", s.libraries > 0);
    // Refresh the overview numbers while a scan runs, and once when it ends.
    if (current === "overview" && ((lastScanRunning && !scanning) || (scanning && Date.now() - lastSummaryAt > 10000))) {
      lastSummaryAt = Date.now(); loadOverview();
    }
    lastScanRunning = scanning;
    if (current === "convert") {
      renderWorker(s.worker);
      if (Date.now() - (loadWorkers.at || 0) > 5000) { loadWorkers.at = Date.now(); loadWorkers(); }
      if (s.workers_online && s.worker.status !== "running") loadJobs(true);
    }
    if (current === "playback" && Date.now() - (loadPlayback.at || 0) > 15000) { loadPlayback.at = Date.now(); loadPlayback(); }
    renderDeep(s.deep);
    if (s.deep.running) scanning = true;
  } catch (e) { $("#activity").textContent = "Can't reach Nativarr"; }
  pollTimer = setTimeout(pollStatus, scanning ? 1500 : 4000);
}
let lastDeepRunning = false;
function renderDeep(d) {
  $("#deep-card").classList.toggle("hidden", !d.running);
  $("#deep-all-btn").disabled = d.running;
  if (d.running) {
    const pct = d.total ? (d.done / d.total) * 100 : 0;
    $("#deep-fill").style.width = pct.toFixed(1) + "%";
    $("#deep-pct").textContent = d.total ? Math.floor(pct) + "%" : "";
    $("#deep-count").textContent = `${num(d.done)} of ${num(d.total)} files · ${num(d.found)} with findings`;
    $("#deep-current").textContent = d.current ? "🎬 " + d.current : "";
    $("#deep-stop").disabled = d.stopping; $("#deep-stop").textContent = d.stopping ? "Stopping…" : "Stop";
  } else if (lastDeepRunning) {
    toast(`Deep check finished: ${num(d.done)} file(s) checked, ${num(d.found)} with findings. See the list on the Overview.`);
    if (current === "overview") loadOverview();
  }
  lastDeepRunning = d.running;
}
$("#deep-all-btn").addEventListener("click", () => run(async () => {
  const r = await api("/api/deep-check/all", { method: "POST" });
  toast(r.started ? "Deep check started" : "A deep check is already running"); pollStatus();
}));
$("#deep-stop").addEventListener("click", () => run(async () => { await api("/api/deep-check/stop", { method: "POST" }); pollStatus(); }));

// Plex path matching
function matchMessage(m) {
  if (!m.configured) return "";
  if (m.error) return `Couldn't read Plex: ${m.error}`;
  const pct = m.our_files ? Math.round((m.matched / m.our_files) * 100) : 0;
  return `Plex knows ${num(m.matched)} of your ${num(m.our_files)} files (${pct}%).` + (m.errors?.length ? ` Problems: ${m.errors.join("; ")}` : "");
}
async function addMapping(sug) {
  const s = await api("/api/settings");
  s.path_mappings = [...s.path_mappings.filter((x) => x.plex !== sug.plex), { plex: sug.plex, local: sug.local }];
  await api("/api/settings", { method: "PUT", body: s });
  toast("Path mapping added"); checkPlexWarning(true);
}
async function checkPlexWarning(refresh) {
  const box = $("#plex-warning");
  try {
    const m = await api("/api/plex/match" + (refresh ? "?refresh=true" : ""));
    const bad = m.configured && !m.error && m.our_files > 0 && m.matched < m.our_files * 0.5;
    box.classList.toggle("hidden", !bad);
    if (bad) {
      box.innerHTML = `<h3>Plex can't see most of your files</h3><p>${esc(matchMessage(m))} Without a path mapping, posters are missing and renames fall back to guessing from file names.</p>`
        + (m.suggestion ? `<p>Plex calls your folder <code>${esc(m.suggestion.plex)}</code>, which is <code>${esc(m.suggestion.local)}</code> here.</p><div class="row"><button class="primary" id="apply-map">Add this path mapping</button></div>`
          : m.example ? `<p class="muted">Example: Plex has <code>${esc(m.example.plex)}</code>, Nativarr has <code>${esc(m.example.ours)}</code>. Add a path mapping in Settings.</p>` : "");
      $("#apply-map")?.addEventListener("click", () => run(() => addMapping(m.suggestion)));
    }
    return m;
  } catch (e) { box.classList.add("hidden"); }
}
$("#plex-match").addEventListener("click", () => run(async () => {
  $("#plex-result").textContent = "Checking… (large libraries take a little while)";
  const m = await checkPlexWarning(true);
  let msg = matchMessage(m || {}) || "Plex isn't set up yet";
  if (m?.suggestion && m.matched < m.our_files * 0.5) msg += ` Suggested mapping: ${m.suggestion.plex} → ${m.suggestion.local} (see the Overview to add it).`;
  $("#plex-result").textContent = msg;
}));

$("#scan-stop").addEventListener("click", () => run(async () => {
  if (!confirm("Stop the scan? Files checked so far are kept, and the next scan picks up the rest.")) return;
  await api("/api/scan/stop", { method: "POST" }); pollStatus();
}));
$("#scan-done-close").addEventListener("click", () => { const b = $("#scan-done"); b.dataset.dismissed = b.dataset.finished; b.classList.add("hidden"); });

// ------------------------------------------------------------------ overview
let plexChecked = false;
async function loadPlexActivity() {
  loadPlexActivity.at = Date.now();
  const d = await api("/api/plex/activity");
  $("#plex-activity").classList.toggle("hidden", !d.configured);
  if (!d.configured) return;
  const list = d.activities;
  $("#pact-note").textContent = d.error ? "" : list.length ? `${list.length} running · updates every few seconds` : "";
  $("#pact-list").innerHTML = d.error ? `<p class="muted">Couldn't ask Plex: ${esc(d.error)}</p>`
    : !list.length ? `<p class="muted">Plex is idle: no scans, intro or credits detection, or analysis running right now.</p>`
    : list.map((a) => `<div class="pact"><b>${esc(a.name)}</b><span class="bar"><div style="width:${a.progress}%"></div></span><span class="num">${a.progress}%</span>
        ${a.subtitle || (a.title && a.title !== a.name) ? `<div class="sub">${esc(a.subtitle || a.title)}</div>` : ""}</div>`).join("");
}
async function loadAlerts() {
  const d = await api("/api/alerts/transcodes");
  const items = d.items;
  loadAlerts.count = items.filter((a) => a.state === "open").length;
  $("#alerts-card").classList.toggle("hidden", !items.length);
  $("#alerts-note").textContent = `last ${d.days} days`;
  $("#alerts-list").innerHTML = items.map((a) => {
    const n = a.needs || {};
    const where = `${a.what === "video" ? "Video" : "Audio"} transcoded on ${esc(a.player || "a player")}${a.user ? " · " + esc(a.user) : ""} · ${ago(a.at)}`;
    let why, acts = "";
    if (a.state === "fixed") {
      why = `<span style="color:var(--ok)">Fixed since: ${esc(a.fixed.message || "done")}.</span> <span class="muted">Play it again to confirm; it leaves this list once it direct plays.</span>`;
    } else if (a.job) {
      why = `<span class="nchip job">${a.job === "running" ? "Working on it…" : "Queued"}</span>`;
    } else if (n.kind && n.kind !== "none" && n.kind !== "check" && !(n.kind === "manual" && /^Plex transcoded/.test(n.detail || ""))) {
      why = `<span class="nchip ${n.kind}">${esc(n.label)}</span> <span class="muted">${esc(n.detail)}</span>`;
      if (["fix_level", "reencode", "convert"].includes(n.kind)) acts += `<button class="small primary" data-afix="${a.file_id}" data-kind="${n.kind}">${NEED_BUTTON[n.kind]}</button>`;
    } else {
      why = `<span class="muted">${a.what === "audio" ? "The file's audio looks fine for this device, so check the player's audio output settings (or the receiver)." : "Nothing in the file explains it. Check the player's quality setting (Original / Maximum), or try Make test clip in the file's details."}</span>`;
    }
    acts += `<button class="small" data-aopen="${a.file_id}">Details</button><button class="small" data-adismiss="${a.file_id}" title="Hide until it transcodes again">Dismiss</button>`;
    return `<div class="alert ${a.state}"><a href="#" class="poster" data-aopen="${a.file_id}">${posterImg(a.file_id)}</a>
      <div><div class="t">${esc(a.title)}</div><div class="m">${where}</div><div class="why">${why}</div></div>
      <div class="acts">${acts}</div></div>`;
  }).join("");
  $$("#alerts-list [data-aopen]").forEach((b) => b.addEventListener("click", (e) => { e.preventDefault(); showDetail(b.dataset.aopen); }));
  $$("#alerts-list [data-adismiss]").forEach((b) => b.addEventListener("click", () => run(async () => {
    await api(`/api/alerts/transcodes/${b.dataset.adismiss}/dismiss`, { method: "POST" }); loadAlerts(); pollStatus();
  })));
  $$("#alerts-list [data-afix]").forEach((b) => b.addEventListener("click", () => run(async () => {
    b.disabled = true;
    await api("/api/jobs", { method: "POST", body: { file_ids: [+b.dataset.afix], kind: "auto" } });
    toast(b.dataset.kind === "fix_level" ? "Level fix queued: it takes seconds." : "Queued. Follow it on the Convert page.");
    loadAlerts();
  })));
}
// ------------------------------------------------------------------ review
async function loadReview() {
  const items = await api("/api/review");
  loadReview.count = items.length;
  $("#review-empty").classList.toggle("hidden", items.length > 0);
  $("#review-list").innerHTML = items.map((it) => {
    const v = it.verdict || {};
    const sizes = it.kind === "kept" && it.new_size
      ? `${gb(it.old_size)} → ${gb(it.new_size)} (would save ${gb(it.old_size - it.new_size)})`
      : `${gb(it.old_size || 0)} · the full encode wasn't run`;
    const samples = it.samples.map((s) => `
      <div class="rv-sample">
        <div class="rv-head"><span class="grade ${s.grade.cls}">${esc(s.grade.label)}</span>
          <b>${esc(it.method)} ${esc(s.score_text)}</b><span class="muted">${it.kind === "kept" ? "Sample" : "Clip"} ${s.n} at ${esc(s.at_text)}</span></div>
        <div class="muted small-text">${esc(s.grade.meaning)}${s.match != null ? ` · best frame match ${s.match.toFixed(2)}` : ""}${s.low != null ? ` · ${s.low} of ${s.frames} frames low` : ""}${s.tries ? (s.grade.cls === "ok" || s.score >= it.minimum ? ` · passed at quality ${s.tries[s.tries.length - 1][0]}` : ` · tried quality ${s.tries.map((t) => t[0]).join(", ")}`) : ""}</div>
        ${s.picture_url ? `<img loading="lazy" src="${s.picture_url}" alt="New file next to the original"><div class="muted small-text">New (left) · original (right)</div>` : ""}
      </div>`).join("");
    const btns = it.kind === "kept"
      ? `<a class="button small" href="/api/review/${it.job_id}/vlc.xspf" title="Downloads a playlist: open it with VLC">▶ Watch in VLC</a>
         <button class="small primary rv-use" data-id="${it.job_id}">Use it anyway</button>
         <button class="small rv-discard" data-id="${it.job_id}">Discard, keep the original</button>`
      : `<a class="button small" href="/api/review/${it.job_id}/vlc.xspf" title="Downloads a playlist: open it with VLC">▶ Watch the original in VLC</a>
         <button class="small rv-anyway" data-id="${it.job_id}">Convert anyway</button>
         <button class="small primary rv-dismiss" data-id="${it.job_id}">Keep the original</button>`;
    return `<div class="card rv ${v.false_alarm ? "false-alarm" : ""}">
      <div class="rv-top"><a href="#" class="poster" data-ropen="${it.file_id}">${posterImg(it.file_id)}</a>
        <div><h3>${esc(it.name)}</h3><div class="muted">${esc(sizes)}${it.worker ? " · on " + esc(it.worker) : ""}${it.finished_at ? " · " + ago(it.finished_at) : ""}</div></div></div>
      <div class="rv-why ${v.false_alarm ? "fa" : ""}"><b>${esc(v.headline || "")}</b>${v.text ? `<div>${esc(v.text)}</div>` : ""}
        <div class="muted small-text">Grades: Excellent 93+ (looks identical) · Good 85+ · Fair 70+ · Poor below 70. Your minimum is ${esc(String(it.minimum))}.</div></div>
      <div class="rv-samples">${samples}</div>
      <div class="rv-acts">${btns}</div></div>`;
  }).join("");
  $$("#review-list [data-ropen]").forEach((b) => b.addEventListener("click", (e) => { e.preventDefault(); showDetail(b.dataset.ropen); }));
  const act = (sel, confirmText, url, done) => $$(`#review-list ${sel}`).forEach((b) => b.addEventListener("click", () => run(async () => {
    if (confirmText && !confirm(confirmText)) return;
    b.disabled = true;
    await api(url(b.dataset.id), { method: "POST" }); toast(done); loadReview(); pollStatus();
  })));
  act(".rv-use", items.length && items[0].backup ? "Replace the original with the new file? The original is kept in your backup folder, so this can be undone."
    : "Replace the original with the new file? There's no backup folder set in Settings, so the original will be gone for good.", (id) => `/api/jobs/${id}/use-kept`, "Using the new file: follow it on the Convert page");
  act(".rv-discard", "Delete the new file and keep the original?", (id) => `/api/jobs/${id}/discard-kept`, "Kept the original");
  act(".rv-anyway", "Convert this file without the picture check?", (id) => `/api/jobs/${id}/convert-anyway`, "Queued: follow it on the Convert page");
  act(".rv-dismiss", "", (id) => `/api/review/${id}/dismiss`, "Kept the original");
}

function NAS_VERSION() { return (window.NATIVARR_VERSION || "").replace(/^v/, ""); }
function workerBehind(v) {
  // A worker older than the NAS: offer the new Setup. (Not newer, and not unknown.)
  const a = String(v || "").split(".").map(Number), b = NAS_VERSION().split(".").map(Number);
  if (!v || !b[0] && b[0] !== 0 || a.some(isNaN) || b.some(isNaN)) return false;
  for (let i = 0; i < Math.max(a.length, b.length); i++) { const x = a[i] || 0, y = b[i] || 0; if (x !== y) return x < y; }
  return false;
}

async function loadOverview() {
  loadAlerts();
  if (plexOn) loadPlexActivity();
  if (!plexChecked) { plexChecked = true; checkPlexWarning(false); }
  const d = await api("/api/summary");
  const st = d.by_status;
  $("#stats").innerHTML = [
    ["", d.files, "Files", gb(d.size) + " total", ""],
    ["ok", st.ok || 0, "Direct play", "", "ok"],
    ["warn", st.warning || 0, "Warnings", "", "warning"],
    ["bad", st.transcode || 0, "Will transcode", "", "transcode"],
    ["save", gb(d.savings), "Could be saved", `${d.candidates} file${d.candidates === 1 ? "" : "s"} as HEVC`, "cand"],
    ["save", gb(d.saved), "Saved so far", `${d.converted} converted`, ""],
    ...(st.error ? [["bad", st.error, "Unreadable", "click to manage", "error"]] : []),
  ].map(([cls, n, l, sub, f]) => `<div class="stat ${cls}" data-filter="${f}"><div class="n">${n}</div><div class="l">${l}${sub ? " · " + sub : ""}</div></div>`).join("");
  $$("#stats .stat").forEach((el) => el.addEventListener("click", () => {
    const f = el.dataset.filter; if (!f) return;
    $("#f-status").value = f === "cand" ? "" : f; $("#f-cand").checked = f === "cand";
    if (f === "cand") $("#f-sort").value = "savings";
    page = 0; show("library");
  }));
  const list = d.issues;
  $("#issue-list").innerHTML = list.length
    ? list.map((i) => `<div class="issue" data-q="${esc(i.message)}"><span class="pill ${i.severity}">${i.severity === "transcode" ? "Transcode" : i.severity === "warning" ? "Warning" : "Info"}</span><div><div>${esc(i.message)}</div><div class="muted">${esc(i.fix)}</div></div><span class="count">${i.count} file${i.count === 1 ? "" : "s"}</span></div>`).join("")
    : `<p class="muted">${d.files ? "Nothing found. Everything should direct play. 🎉" : "Run a scan to see results."}</p>`;
  $$("#issue-list .issue").forEach((el) => el.addEventListener("click", () => { issueFilter = el.dataset.q; $("#f-status").value = ""; page = 0; show("library"); }));
}
$("#scan-btn").addEventListener("click", () => run(async () => { await api("/api/scan", { method: "POST" }); toast("Scan started"); pollStatus(); }));
$("#full-scan-btn").addEventListener("click", () => run(async () => { await api("/api/scan?full=true", { method: "POST" }); toast("Full rescan started"); pollStatus(); }));

// ------------------------------------------------------------------ library
let page = 0, issueFilter = "", libView = "files", groupFilter = null;
const PAGE = 100;
const selected = new Map(); // id -> {savings, codec}
function libFilters() {
  return { q: $("#f-q").value, needs: $("#f-needs").value, status: $("#f-status").value,
    candidates: $("#f-cand").checked, issue: issueFilter, limit: PAGE, offset: page * PAGE };
}
async function loadFiles() {
  loadNeedsCounts();
  const grouped = libView === "groups";
  $("#file-table").closest(".table-wrap").classList.toggle("hidden", grouped);
  $("#group-wrap").classList.toggle("hidden", !grouped);
  $("#file-actions").classList.toggle("hidden", grouped);
  $("#f-q").placeholder = grouped ? "Search shows and movies" : "Search file names";
  $("#group-chip").classList.toggle("hidden", grouped || !groupFilter);
  if (groupFilter) $("#group-chip").innerHTML = `<span>Showing <b>${esc(groupFilter.group)}</b></span><button class="small" id="group-clear">Show all files</button>`;
  $("#group-clear")?.addEventListener("click", () => { groupFilter = null; page = 0; loadFiles(); });
  if (grouped) return loadGroups();
  const p = new URLSearchParams({ ...libFilters(), sort: $("#f-sort").value,
    ...(groupFilter ? { library: groupFilter.library, group: groupFilter.group } : {}) });
  const d = await api("/api/files?" + p);
  $("#lib-count").textContent = `${d.total} file${d.total === 1 ? "" : "s"}` + (issueFilter ? ` with “${issueFilter}” (clear search to reset)` : "");
  $("#page").textContent = `Page ${page + 1} of ${Math.max(1, Math.ceil(d.total / PAGE))}`;
  $("#prev").disabled = page === 0; $("#next").disabled = (page + 1) * PAGE >= d.total;
  $("#file-table tbody").innerHTML = d.items.map((f) => {
    const n = f.needs || { kind: "none", label: "Nothing", detail: "" };
    return `<tr>
      <td><input type="checkbox" class="sel" value="${f.id}" data-savings="${f.savings || 0}" data-codec="${esc(f.codec || "")}" data-fix="${esc(f.fix || "")}" data-needs="${esc(n.kind)}" ${selected.has(f.id) ? "checked" : ""}></td>
      <td class="poster-col"><a href="#" data-id="${f.id}" class="poster" tabindex="-1">${posterImg(f.id)}</a></td>
      <td class="name"><a href="#" data-id="${f.id}"><div class="f">${esc(f.name)}</div></a><div class="d">${esc(f.folder)}</div></td>
      <td>${nobreak(f.video)}</td><td>${nobreak(f.audio)}</td>
      <td class="num">${gb(f.size)}</td>
      <td><span class="pill ${f.status}">${STATUS_LABEL[f.status] || f.status}</span></td>
      <td>${needsCell(f, n)}</td></tr>`;
  }).join("") || `<tr><td colspan="8" class="muted">No files match.</td></tr>`;
  $$("#file-table .sel").forEach((c) => c.addEventListener("change", () => { toggleSel(c); updateSel(); }));
  $$("#file-table a[data-id]").forEach((a) => a.addEventListener("click", (e) => { e.preventDefault(); showDetail(a.dataset.id); }));
  $$("#file-table [data-do]").forEach((b) => b.addEventListener("click", () => run(async () => {
    if (b.dataset.do === "details") return showDetail(b.dataset.id);
    b.disabled = true;
    const r = await api("/api/jobs", { method: "POST", body: { file_ids: [+b.dataset.id], kind: "auto" } });
    toast(r.added ? (b.dataset.do === "fix_level" ? "Level fix queued: it takes seconds." : "Queued. Follow it on the Convert page.") : "Already queued");
    loadFiles();
  })));
  $("#sel-all").checked = false; updateSel();
}
const nobreak = (t) => esc(t).replace(/-/g, "\u2011");  // keep "E-AC3" on one line
const NEED_BUTTON = { fix_level: "Fix level", reencode: "Re-encode", convert: "Convert", manual: "Details", unreadable: "Details" };
function needsCell(f, n) {
  if (f.job) return `<div class="need"><span class="nchip job">${f.job === "running" ? "Working on it…" : "Queued"}</span></div>`;
  if (n.kind === "none") return `<span class="muted">—</span>`;
  const detail = n.kind === "unreadable" ? f.error : n.detail;
  const btn = NEED_BUTTON[n.kind] ? `<button class="small act" data-do="${n.kind === "unreadable" ? "details" : n.kind === "manual" ? "details" : n.kind}" data-id="${f.id}">${NEED_BUTTON[n.kind]}</button>` : "";
  return `<div class="need"><div><span class="nchip ${n.kind}">${esc(n.label)}</span>${detail ? `<div class="why">${esc(detail)}</div>` : ""}</div>${btn}</div>`;
}
let needsAt = 0;
async function loadNeedsCounts() {
  if (Date.now() - needsAt < 10000) return;
  needsAt = Date.now();
  const c = await api("/api/files/needs");
  const any = ["fix_level", "reencode", "convert", "manual"].reduce((t, k) => t + (c[k] || 0), 0);
  $$("#f-needs option").forEach((o) => {
    const base = o.dataset.base || (o.dataset.base = o.textContent);
    const count = o.value === "any" ? any : o.value ? c[o.value] || 0 : null;
    o.textContent = count === null ? base : `${base} (${num(count)})`;
  });
}
const NEED_ORDER = ["fix_level", "reencode", "convert", "manual", "unreadable", "check"];
async function loadGroups() {
  const sort = { path: "name", size: "size", needs: "needs", savings: "savings" }[$("#f-sort").value] || "name";
  const d = await api("/api/files/groups?" + new URLSearchParams({ ...libFilters(), sort }));
  $("#lib-count").textContent = `${num(d.total)} show${d.total === 1 ? "" : "s"} and movie folders`;
  $("#page").textContent = `Page ${page + 1} of ${Math.max(1, Math.ceil(d.total / PAGE))}`;
  $("#prev").disabled = page === 0; $("#next").disabled = (page + 1) * PAGE >= d.total;
  $("#group-table tbody").innerHTML = d.items.map((g, i) => {
    const chips = NEED_ORDER.filter((k) => g.needs[k]).map((k) =>
      `<span class="nchip ${k}">${esc({ fix_level: "Fix level", reencode: "Re-encode", convert: "Convert", manual: "Needs a look", unreadable: "Unreadable", check: "Check" }[k])} ${num(g.needs[k])}</span>`).join("");
    const unit = g.kind === "tv" ? "episode" : "file";
    return `<tr>
      <td class="poster-col"><a href="#" class="poster" data-open="${i}" tabindex="-1">${posterImg(g.first_id)}</a></td>
      <td class="name"><a href="#" data-open="${i}"><div class="gname">${esc(g.group)}</div></a><div class="d">${esc(g.library_name)} · ${num(g.files)} ${unit}${g.files === 1 ? "" : "s"}${g.transcode ? ` · <span style="color:var(--bad)">${num(g.transcode)} will transcode</span>` : ""}</div></td>
      <td class="num">${gb(g.size)}${g.savings ? `<div class="muted" style="font-size:12px">−${gb(g.savings)} possible</div>` : ""}</td>
      <td><div class="chips">${chips || '<span class="muted">Plays fine</span>'}</div></td>
      <td class="acts">${g.doable ? `<button class="small primary" data-gdo="${i}">Do what's needed (${num(g.doable)})</button>` : ""}<button class="small" data-open="${i}">Open</button></td></tr>`;
  }).join("") || `<tr><td colspan="5" class="muted">Nothing matches.</td></tr>`;
  $$("#group-table [data-open]").forEach((el) => el.addEventListener("click", (e) => {
    e.preventDefault();
    const g = d.items[+el.dataset.open];
    groupFilter = { library: g.library, group: g.group }; libView = "files"; page = 0;
    $$("#lib-view button").forEach((b) => b.classList.toggle("active", b.dataset.v === "files"));
    loadFiles();
  }));
  $$("#group-table [data-gdo]").forEach((b) => b.addEventListener("click", () => run(async () => {
    const g = d.items[+b.dataset.gdo];
    const parts = [["fix_level", "level fix (lossless, seconds each)"], ["reencode", "re-encode to HEVC"], ["convert", "convert to save space"]]
      .filter(([k]) => g.needs[k]).map(([k, t]) => `${g.needs[k]} × ${t}`);
    if (!confirm(`${g.group}: queue ${g.doable} file(s)?\n\n${parts.join("\n")}\n\nEvery result is checked before it replaces the original.`)) return;
    b.disabled = true;
    const r = await api("/api/jobs/group", { method: "POST", body: { library: g.library, group: g.group } });
    toast(`${g.group}: ${r.added} queued. Follow them on the Convert page.`); needsAt = 0; loadFiles();
  })));
}
$$("#lib-view button").forEach((b) => b.addEventListener("click", () => {
  $$("#lib-view button").forEach((x) => x.classList.toggle("active", x === b));
  libView = b.dataset.v; page = 0; if (libView === "groups") groupFilter = null; loadFiles();
}));
function posterImg(id) {
  return `<img src="/api/poster/${id}" alt="" loading="lazy" decoding="async" onerror="posterRetry(this)">`;
}
// A poster can fail while Plex's file list is (re)loading or Plex is busy: try again a few times, waiting a
// little longer each time, before leaving the placeholder.
function posterRetry(img) {
  const n = +(img.dataset.tries || 0);
  if (n >= 4) { img.remove(); return; }
  img.dataset.tries = n + 1;
  setTimeout(() => {
    if (!img.isConnected) return;
    const base = img.src.split("?")[0];
    img.src = `${base}?r=${n + 1}`;
  }, [1500, 4000, 10000, 25000][n]);
}
function toggleSel(c) { c.checked ? selected.set(+c.value, { savings: +c.dataset.savings, codec: c.dataset.codec, fix: c.dataset.fix, needs: c.dataset.needs }) : selected.delete(+c.value); }
const DOABLE = ["fix_level", "reencode", "convert"];
function selIds(test) { return [...selected].filter(([, v]) => test(v)).map(([id]) => id); }
function updateSel() {
  const rep = selIds((v) => v.codec === "hevc").length, doable = selIds((v) => DOABLE.includes(v.needs)).length;
  $("#do-selected").disabled = !doable; $("#do-selected").textContent = doable ? `Do what's needed (${doable})` : "Do what's needed";
  const all = selected.size;
  $("#plex-selected").classList.toggle("hidden", !plexOn);
  $("#plex-selected").disabled = !all; $("#plex-selected").textContent = all ? `Make Plex re-read (${all})` : "Make Plex re-read";
  $("#repair-selected").disabled = !rep; $("#repair-selected").textContent = rep ? `Repair selected (${rep})` : "Repair selected";
}
let qTimer;
$("#f-q").addEventListener("input", () => { clearTimeout(qTimer); qTimer = setTimeout(() => { if (!$("#f-q").value) issueFilter = ""; page = 0; loadFiles(); }, 300); });
["#f-needs", "#f-status", "#f-sort", "#f-cand"].forEach((s) => $(s).addEventListener("change", () => { page = 0; loadFiles(); }));
$("#prev").addEventListener("click", () => { page--; loadFiles(); });
$("#next").addEventListener("click", () => { page++; loadFiles(); });
$("#sel-all").addEventListener("change", (e) => { $$("#file-table .sel").forEach((c) => { c.checked = e.target.checked; toggleSel(c); }); updateSel(); });
$("#repair-selected").addEventListener("click", () => run(async () => {
  const ids = selIds((v) => v.codec === "hevc");
  if (!confirm(`Repair ${ids.length} file(s)? Each is copied with its video stream headers rebuilt (nothing re-encoded), checked, then swapped in. Repairs start right away.`)) return;
  const r = await api("/api/jobs", { method: "POST", body: { file_ids: ids, kind: "repair" } });
  selected.clear(); toast(`${r.added} repair(s) queued. Follow them on the Convert page.`); loadFiles();
}));
$("#plex-selected").addEventListener("click", () => run(async () => {
  const r = await api("/api/plex/reanalyze", { method: "POST", body: { file_ids: [...selected.keys()] } });
  selected.clear(); loadFiles();
  toast(`Plex is re-reading ${r.asked} file(s)` + (r.unknown ? `; ${r.unknown} aren't listed in Plex` : "") + ". Give it a few minutes.");
}));
$("#do-selected").addEventListener("click", () => run(async () => {
  const ids = selIds((v) => DOABLE.includes(v.needs));
  const count = (k) => selIds((v) => v.needs === k).length;
  const parts = [["fix_level", "level fix (lossless, seconds each)"], ["reencode", "re-encode to HEVC"], ["convert", "convert to save space"]]
    .filter(([k]) => count(k)).map(([k, t]) => `${count(k)} × ${t}`);
  if (!confirm(`Queue ${ids.length} file(s)?\n\n${parts.join("\n")}\n\nEvery result is checked before it replaces the original. Files that need a look are left alone.`)) return;
  const r = await api("/api/jobs", { method: "POST", body: { file_ids: ids, kind: "auto" } });
  selected.clear(); needsAt = 0; toast(`${r.added} queued. Follow them on the Convert page.`); loadFiles();
}));

function deepHtml(d) {
  const yes = (v) => (v ? "<b>Yes</b>" : "No");
  return `<h4>Deep check <span class="muted" style="font-weight:400">(first ${d.frames} frames)</span></h4>
    <div class="kv"><div>Tier</div><div>${d.tier === "High" ? "<b>High</b>" : "Main"}</div>
    <div>Level</div><div>${esc(d.level)}</div><div>Coded size</div><div>${esc(d.coded_size)}</div>
    <div>Hidden Dolby Vision</div><div>${yes(d.dolby_vision_rpu)}${d.dolby_vision_el ? " (with enhancement layer)" : ""}</div>
    <div>HDR10+ / T.35 data</div><div>${yes(d.t35_metadata)}</div>
    <div>Stored headers match stream</div><div>${!("header_mismatch" in d) ? '<span class="muted">Not checked (run the deep check again)</span>' : d.header_mismatch.length ? "<b>No</b>: " + esc(d.header_mismatch.join("; ")) : "Yes"}</div>
    <div>NAL unit types</div><div class="muted">${esc(Object.entries(d.nal_types).map(([k, v]) => k + "×" + v).join(", "))}</div></div>`;
}
async function showDetail(id) {
  const f = await api("/api/files/" + id);
  const p = f.probe || {}, a = f.analysis || { issues: [] };
  const v = (p.video || []).map((x) => {
    const bits = [`${codecName(x.codec)}${x.profile ? " " + x.profile : ""}${x.level ? " · Level " + x.level : ""}`,
      `${x.width}×${x.height}${x.fps ? " · " + x.fps + " fps" : ""}${x.interlaced ? " · interlaced" : ""}`,
      `${x.bit_depth}-bit ${x.pix_fmt || ""}${x.hdr ? " · " + (HDR[x.hdr] || x.hdr) : ""}${x.dv_profile ? " profile " + x.dv_profile : ""}`];
    if (x.bitrate) bits.push((x.bitrate / 1e6).toFixed(1) + " Mbps");
    return bits.map(esc).join("<br>");
  }).join("<br>");
  const ch = (n) => ({ 1: "mono", 2: "stereo", 6: "5.1", 8: "7.1" }[n] || `${n} channels`);
  const audioLine = (x) => `${esc(x.language)}: ${esc(x.profile && x.profile !== "LC" ? x.profile : codecName(x.codec))} ${ch(x.channels)}${x.default ? " (default)" : ""}${x.title ? ` <span class="muted">${esc(x.title)}</span>` : ""}`;
  const audios = p.audio || [], subs = p.subtitles || [];
  // Long track lists (some Blu-ray rips carry 13 audio and 40 subtitle tracks) are compacted, with Show all.
  const AUDIO_SHOWN = 6;
  const audioHtml = audios.length ? audios.map((x, i) => `<div class="line${i >= AUDIO_SHOWN ? " extra hidden" : ""}">${audioLine(x)}</div>`).join("")
    + (audios.length > AUDIO_SHOWN ? `<a href="#" class="more" data-more="audio">Show all ${audios.length} audio tracks</a>` : "") : `<span class="muted">None</span>`;
  const byLang = {};
  subs.forEach((x) => { const k = x.language || "und"; (byLang[k] = byLang[k] || []).push(x); });
  const codecs = [...new Set(subs.map((x) => codecName(x.codec)))];
  const subChips = Object.entries(byLang).map(([lang, xs]) => `<span class="chip">${esc(lang)}${xs.length > 1 ? " ×" + xs.length : ""}${xs.some((x) => x.forced) ? " (forced)" : ""}${codecs.length > 1 ? " · " + esc([...new Set(xs.map((x) => codecName(x.codec)))].join("/")) : ""}</span>`).join("");
  const subsHtml = !subs.length ? `<span class="muted">None</span>` : subs.length <= 4
    ? subs.map((x) => `<div class="line">${esc(x.language)}: ${esc(codecName(x.codec))}${x.forced ? " (forced)" : ""}</div>`).join("")
    : `<div class="chips">${subChips}</div><div class="muted small-text">${subs.length} tracks${codecs.length === 1 ? ", all " + esc(codecs[0]) : ""} · <a href="#" class="more" data-more="subs">Show all</a></div>
       <div class="subs-all hidden">${subs.map((x) => `<div class="line">${esc(x.language)}: ${esc(codecName(x.codec))}${x.forced ? " (forced)" : ""}${x.title ? ` <span class="muted">${esc(x.title)}</span>` : ""}</div>`).join("")}</div>`;
  $("#detail-body").innerHTML = `<div class="d-grid"><div class="d-main"><div class="detail-head"><div class="poster big">${posterImg(f.id)}</div><h3 style="word-break:break-word">${esc(f.path.split("/").pop())}</h3></div>
    <div class="kv"><div>Folder</div><div>${esc(f.path.split("/").slice(0, -1).join("/"))}</div>
    <div>Size</div><div>${gb(f.size)}${p.duration ? " · " + Math.round(p.duration / 60) + " min" : ""}${p.bitrate ? " · " + (p.bitrate / 1e6).toFixed(1) + " Mbps" : ""}</div>
    ${f.probe ? `<div>Container</div><div>${esc(containerName(p.container))}</div><div>Video</div><div>${v}</div>` : ""}</div>
    ${f.probe ? `<div class="tracks"><h5>Audio (${audios.length})</h5>${audioHtml}<h5>Subtitles (${subs.length})</h5>${subsHtml}</div>` : ""}</div>
    <div class="d-side">
    ${a.needs && a.needs.kind !== "none" ? `<div class="need-box"><span class="nchip ${a.needs.kind}">${esc(a.needs.label)}</span> ${esc(a.needs.detail)}</div>` : ""}
    ${f.picture ? `<div class="need-box picture-box"><b>Picture:</b> ${esc(f.picture.label)} <span class="muted">(${esc(f.picture.why)}${f.picture.three_d ? "; " + esc(f.picture.why_3d) : ""})</span>
      <label class="inline">Set it by hand <select id="d-content"><option value="auto">Auto</option><option value="animation_classic">Classic animation (grainy)</option><option value="animation_digital">Digital animation</option><option value="live">Live action</option></select></label></div>` : ""}
    ${!f.probe ? "" : `<h4>Findings</h4>`}${!f.probe ? "" : a.issues.length ? a.issues.map((i) => `<div class="issue"><span class="pill ${i.severity}">${i.severity}</span><div>${esc(i.message)}<div class="muted">${esc(i.fix)}</div></div></div>`).join("") : '<p class="muted">Direct plays with no issues.</p>'}
    ${f.probe_error ? `<div class="error-box"><b>Couldn't read this file:</b> ${esc(f.error_explained)}<div class="muted" style="font-size:12px;margin-top:4px">ffmpeg said: ${esc(f.probe_error)}</div><div class="muted" style="font-size:12px;margin-top:4px">Fix it by replacing the file (for example, download it again), or ignore or delete it below.</div></div>` : ""}
    ${f.ignored ? `<p class="muted">This file is <b>ignored</b>: it's left out of reports, counts, conversions and scans.</p>` : ""}
    ${p.deep ? deepHtml(p.deep) : ""}
    </div></div>
    <div class="d-actions"><div class="row">${a.fix ? `<button class="primary" id="d-fix" title="${a.fix.action === "relabel" ? "Rewrites the level in the video headers. Nothing is re-encoded." : "Re-encodes the video to plain HEVC the device can decode. Kept even if it isn't smaller."}">${esc(a.fix.label)}</button>` : ""}${f.savings ? `<button class="${a.fix ? "" : "primary"}" id="d-queue">Convert to HEVC</button>` : ""}${f.probe ? vlcLinks(f.id, f.has_backup).replaceAll("button small", "button") : ""}<button id="d-recheck">Re-check this file</button>${plexOn ? `<button id="d-plex" title="Plex decides direct play from what it stored about the file. Use this after a file was fixed or replaced.">Make Plex re-read this file</button>` : ""}<button id="d-ignore">${f.ignored ? "Stop ignoring" : "Ignore"}</button><button id="d-delete" class="danger">Delete file</button>${(p.video || [])[0]?.codec === "hevc" ? `<button id="d-repair" title="Rebuilds the video's stream headers without re-encoding. Fast and lossless.">Repair</button>` : ""}${f.test_clips ? `<button id="d-clips-del" title="Remove the Nativarr Test Clips folder for this library">Delete test clips (${f.test_clips})</button>` : ""}${f.probe ? `<button id="d-clip" title="Copies the first 10 minutes with rebuilt headers and simple audio, so you can test it on your TV">Make test clip</button>` : ""}${(p.video || [])[0]?.codec === "hevc" ? `<button id="d-deep">${p.deep ? "Run deep check again" : "Deep check"}</button>` : ""}</div></div>`;
  $$("#detail-body [data-more]").forEach((m) => m.addEventListener("click", (e) => {
    e.preventDefault();
    if (m.dataset.more === "audio") $$("#detail-body .tracks .extra").forEach((x) => x.classList.remove("hidden"));
    else { $("#detail-body .subs-all").classList.remove("hidden"); $("#detail-body .tracks .chips").classList.add("hidden"); }
    m.remove();
  }));
  if ($("#d-content")) {
    $("#d-content").value = f.content || "auto";
    $("#d-content").addEventListener("change", () => run(async () => {
      await api(`/api/files/${f.id}/content`, { method: "PUT", body: { content: $("#d-content").value } });
      toast("Saved: used for this file's next conversion"); showDetail(f.id);
    }));
  }
  $("#d-plex")?.addEventListener("click", () => run(async () => {
    const b = $("#d-plex"); b.disabled = true; b.textContent = "Asking Plex…";
    try { await api(`/api/files/${f.id}/plex-analyze`, { method: "POST" }); toast("Plex is re-reading the file. Give it a minute, then play it again."); b.textContent = "Plex is re-reading it"; }
    catch (e) { b.disabled = false; b.textContent = "Make Plex re-read this file"; throw e; }
  }));
  $("#d-fix")?.addEventListener("click", () => run(async () => {
    await api("/api/jobs", { method: "POST", body: { file_ids: [f.id], kind: "fix" } });
    toast(a.fix.action === "relabel" ? "Level fix queued: it starts right away and takes seconds." : "Re-encode queued. Follow it on the Convert page.");
    $("#detail").close(); if (current === "library") loadFiles();
  }));
  $("#d-repair")?.addEventListener("click", () => run(async () => {
    if (!confirm("Repair this file? Nativarr copies the whole movie with the video stream headers rebuilt (nothing is re-encoded), checks the copy, then replaces the original. This runs right away and takes a few minutes for a large file.")) return;
    await api("/api/jobs", { method: "POST", body: { file_ids: [f.id], kind: "repair" } });
    toast("Repair queued. Follow it on the Convert page."); $("#detail").close();
  }));
  $("#d-clips-del")?.addEventListener("click", () => run(async () => {
    const d = await api(`/api/files/${f.id}/test-clips`, { method: "DELETE" }); toast(`Deleted ${d.deleted} test file(s)`); showDetail(f.id);
  }));
  $("#d-clip")?.addEventListener("click", () => run(async () => {
    const b = $("#d-clip"); b.disabled = true; b.textContent = "Making test clip…";
    try {
      const r = await api(`/api/files/${f.id}/test-clip`, { method: "POST" });
      b.textContent = "Test clip ready";
      const box = document.createElement("div"); box.className = "card hint"; box.style.marginTop = "12px";
      box.innerHTML = `<b>Test clip made:</b> “${esc(r.title)}”<ul style="margin:6px 0 8px 18px;padding:0">${r.changes.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>
        <div class="muted">It's in the “Nativarr Test Clips” folder of this library. Scan the library in Plex if it doesn't show up, then play it on your TV.</div>
        <div class="row"><button id="d-clip-del" class="small">Delete test clips</button></div>`;
      $("#detail-body").appendChild(box);
      $("#d-clip-del").addEventListener("click", () => run(async () => { const d = await api(`/api/files/${f.id}/test-clips`, { method: "DELETE" }); toast(`Deleted ${d.deleted} test file(s)`); box.remove(); }));
    } catch (e) { b.disabled = false; b.textContent = "Make test clip"; throw e; }
  }));
  $("#d-deep")?.addEventListener("click", () => run(async () => {
    const b = $("#d-deep"); b.disabled = true; b.textContent = "Reading video headers…";
    try { await api(`/api/files/${f.id}/deep-check`, { method: "POST" }); showDetail(f.id); }
    catch (e) { b.disabled = false; b.textContent = "Deep check"; throw e; }
  }));
  $("#d-ignore").addEventListener("click", () => run(async () => {
    await api(`/api/files/${f.id}/ignore`, { method: "POST", body: { ignored: !f.ignored } });
    toast(f.ignored ? "No longer ignored. It's included again from the next scan." : "Ignored. It won't show up in reports or scans.");
    $("#detail").close(); if (current === "library") loadFiles(); else if (current === "overview") loadOverview();
  }));
  $("#d-delete").addEventListener("click", () => run(async () => {
    const name = f.path.split("/").pop();
    const extra = f.sidecars?.length ? `\n\nThese matching files will be deleted too:\n${f.sidecars.join("\n")}` : "";
    if (!confirm(`Delete “${name}” from your NAS?${extra}\n\nIf the Recycle Bin is turned on for this shared folder, the files go there and can be restored. Otherwise they're deleted permanently.`)) return;
    const r = await api(`/api/files/${f.id}`, { method: "DELETE" });
    toast(r.recycle_bin ? `Moved ${r.deleted.length} file(s) to the Recycle Bin` : `Deleted ${r.deleted.length} file(s)`); $("#detail").close();
    if (current === "library") loadFiles(); else if (current === "overview") loadOverview();
  }));
  $("#d-recheck").addEventListener("click", () => run(async () => { $("#d-recheck").disabled = true; $("#d-recheck").textContent = "Checking…"; await api(`/api/files/${f.id}/recheck`, { method: "POST" }); showDetail(f.id); }));
  $("#d-queue")?.addEventListener("click", () => run(async () => { await api("/api/jobs", { method: "POST", body: { file_ids: [f.id] } }); toast("Added to the queue"); $("#detail").close(); }));
  $("#detail").showModal();
}

// ------------------------------------------------------------------ rename
const rsel = new Set();
let rStatus = "pending", rRows = [];
const R_HELP = {
  pending: "Suggested names you haven't approved yet. Select the ones you want and click Rename selected.",
  applied: "Files Nativarr renamed, newest first. Select any to put the old names back.",
  conflict: "Another file already has the suggested name, so these were left alone.",
  unmatched: "Neither Plex nor the file name gave a confident match. Fix these in Plex (Match…), then Find files to rename again.",
  error: "Renames that failed. The note says why.",
};
async function loadRenameCounts() {
  const c = await api("/api/renames/counts");
  $$("#r-tabs button").forEach((b) => { $(".cnt", b).textContent = num(c[b.dataset.rs] || 0); });
}
async function loadRenames() {
  const status = rStatus;
  loadRenameCounts();
  rRows = await api(`/api/renames?status=${status}&q=${encodeURIComponent($("#r-q").value)}`);
  rsel.clear();
  const canPick = status !== "error";
  $("#r-help").textContent = R_HELP[status];
  $("#r-col-a").textContent = status === "applied" ? "Old name" : "Current";
  $("#r-col-b").textContent = status === "applied" ? "Renamed to" : "New name";
  // Group by show (or movie folder), keeping the order the server gave (newest first under Renamed).
  const groups = new Map();
  rRows.forEach((r) => { const k = r.group || ""; if (!groups.has(k)) groups.set(k, []); groups.get(k).push(r); });
  const many = [...groups.values()].some((rows) => rows.length > 1);  // headers help only when shows have several files
  rRows = [...groups.values()].flat();
  let gi = 0;
  const header = (name, rows) => `<tr class="rgroup"><td>${canPick ? `<input type="checkbox" class="rg" data-g="${gi}">` : ""}</td>
    <td colspan="4"><b>${esc(name || "Other")}</b> <span class="muted">· ${num(rows.length)} file${rows.length === 1 ? "" : "s"}</span></td></tr>`;
  const rowHtml = (r, g) => `<tr data-grp="${g}">
    <td>${canPick ? `<input type="checkbox" class="rs" value="${r.id}">` : ""}</td>
    <td class="name"><div class="f">${esc(r.old_path.split("/").pop())}</div><div class="d">${esc(r.old_path.split("/").slice(0, -1).join("/"))}</div></td>
    <td class="name">${r.new_path ? `<div class="f">${esc(r.new_path.split("/").pop())}</div><div class="d">${esc(r.new_path.split("/").slice(0, -1).join("/"))}</div>` : ""}${r.note ? `<div class="issues-mini">${esc(r.note)}</div>` : ""}</td>
    <td>${r.source === "plex" ? "Plex" : r.source === "filename" ? "File name" : ""}${status === "applied" && r.applied_at ? `<div class="muted" style="font-size:12px">${ago(r.applied_at)}</div>` : ""}</td>
    <td>${status === "applied" ? `<button class="small undo" data-id="${r.id}">Undo</button>` : ""}</td></tr>`;
  $("#rename-table tbody").innerHTML = [...groups.entries()].map(([name, rows]) => {
    const html = (many ? header(name, rows) : "") + rows.map((r) => rowHtml(r, gi)).join("");
    gi++;
    return html;
  }).join("")
    || `<tr><td colspan="5" class="muted">${$("#r-q").value ? "Nothing matches that search." : status === "pending" ? "Nothing here. Click “Find files to rename” to check your library." : "Nothing here."}</td></tr>`;
  $$("#rename-table .rs").forEach((c) => c.addEventListener("change", () => { c.checked ? rsel.add(+c.value) : rsel.delete(+c.value); syncGroupBoxes(); updRsel(); }));
  $$("#rename-table .rg").forEach((g) => g.addEventListener("change", () => {
    $$(`#rename-table tr[data-grp="${g.dataset.g}"] .rs`).forEach((c) => { c.checked = g.checked; c.checked ? rsel.add(+c.value) : rsel.delete(+c.value); });
    updRsel();
  }));
  $$("#rename-table .undo").forEach((b) => b.addEventListener("click", () => run(async () => {
    const r = await api("/api/renames/undo", { method: "POST", body: { ids: [+b.dataset.id] } });
    toast(r.undone ? "Rename undone" + (r.plex ? `. ${r.plex}` : "") : r.errors[0]); loadRenames();
  })));
  $("#rsel-all").checked = false;
  $("#rsel-all").disabled = !canPick;
  $("#apply-btn").classList.toggle("hidden", status !== "pending");
  $("#undo-btn").classList.toggle("hidden", status !== "applied");
  $("#dismiss-btn").classList.toggle("hidden", status === "applied" || status === "error");
  updRsel();
}
$$("#r-tabs button").forEach((b) => b.addEventListener("click", () => run(async () => {
  $$("#r-tabs button").forEach((x) => x.classList.toggle("active", x === b));
  rStatus = b.dataset.rs; await loadRenames();
})));
let rqTimer;
$("#r-q").addEventListener("input", () => { clearTimeout(rqTimer); rqTimer = setTimeout(() => run(loadRenames), 300); });
$("#undo-btn").addEventListener("click", () => run(async () => {
  const ids = [...rsel];
  if (!confirm(`Put the old names back on ${ids.length} file(s)? Subtitles and other files that moved with them go back too.`)) return;
  $("#undo-btn").disabled = true; $("#undo-btn").textContent = "Undoing…";
  const r = await api("/api/renames/undo", { method: "POST", body: { ids } });
  toast(`Undid ${r.undone} rename(s)` + (r.errors.length ? `, ${r.errors.length} failed: ${r.errors[0]}` : "") + (r.plex ? `. ${r.plex}` : ""));
  loadRenames();
}));
function syncGroupBoxes() {
  $$("#rename-table .rg").forEach((g) => {
    const boxes = $$(`#rename-table tr[data-grp="${g.dataset.g}"] .rs`);
    const on = boxes.filter((c) => c.checked).length;
    g.checked = on === boxes.length && on > 0; g.indeterminate = on > 0 && on < boxes.length;
  });
}
function updRsel() {
  const n = rsel.size;
  $("#apply-btn").disabled = !n; $("#dismiss-btn").disabled = !n; $("#undo-btn").disabled = !n;
  $("#apply-btn").textContent = n ? `Rename selected (${num(n)})` : "Rename selected";
  $("#undo-btn").textContent = n ? `Undo selected (${num(n)})` : "Undo selected";
  $("#dismiss-btn").textContent = n ? `Ignore selected (${num(n)})` : "Ignore selected";
  $("#r-selcount").textContent = rRows.length ? `${num(n)} of ${num(rRows.length)} selected` : "";
}
$("#rsel-all").addEventListener("change", (e) => { $$("#rename-table .rs").forEach((c) => { c.checked = e.target.checked; c.checked ? rsel.add(+c.value) : rsel.delete(+c.value); }); syncGroupBoxes(); updRsel(); });
$("#preview-btn").addEventListener("click", () => run(async () => {
  $("#rename-msg").textContent = "Checking names…";
  const c = await api("/api/renames/preview", { method: "POST" });
  $("#rename-msg").textContent = `${c.pending} to rename · ${c.conflict} conflicts · ${c.unmatched} couldn't be matched · ${c.already_ok} already named correctly` + (c.plex_error ? ` · Plex: ${c.plex_error} (used file names instead)` : "");
  rStatus = "pending"; $$("#r-tabs button").forEach((x) => x.classList.toggle("active", x.dataset.rs === "pending")); loadRenames();
}));
$("#apply-btn").addEventListener("click", () => run(async () => {
  if (!confirm(`Rename ${rsel.size} file(s)? They'll appear under Renamed, where you can undo any of them.`)) return;
  const r = await api("/api/renames/apply", { method: "POST", body: { ids: [...rsel] } });
  toast(`Renamed ${r.renamed} file(s)` + (r.errors.length ? `, ${r.errors.length} failed` : "") + (r.plex ? `. ${r.plex}` : "")); loadRenames();
}));
$("#dismiss-btn").addEventListener("click", () => run(async () => { await api("/api/renames/dismiss", { method: "POST", body: { ids: [...rsel] } }); loadRenames(); }));

// ------------------------------------------------------------------ convert
const ENCODER_LABEL = { hevc_nvenc: "NVIDIA NVENC", hevc_amf: "AMD AMF", hevc_vaapi: "GPU (VAAPI)", hevc_qsv: "Intel Quick Sync (QSV)", libx265: "Software x265" };
function renderWorker(w) {
  const label = { idle: "Idle", running: "Converting", waiting: "Waiting" }[w.status] || w.status;
  const hw = w.hardware?.length ? w.hardware.join(", ") : "No GPU found, so conversions use the CPU (slow)";
  $("#worker-card").innerHTML = `<h3>${label}${w.paused ? " (paused)" : ""}</h3><div class="muted">${esc(w.detail || (w.status === "idle" ? "Nothing in the queue." : ""))}</div><div class="muted">Using: <b>${esc(ENCODER_LABEL[w.encoder] || w.encoder || "checking…")}</b> · Hardware: ${esc(hw)}</div>`;
  $("#pause-btn").textContent = w.paused ? "Resume" : "Pause";
  $("#pause-btn").dataset.paused = w.paused ? "1" : "";
  if (w.status === "running") loadJobs(true);
}
function jobActions(j) {
  // After a picture-check skip: use the kept encode, discard it, or convert again without the check.
  if (j.status !== "skipped") return "";
  const m = j.message || "";
  const picture = m.includes("Picture quality dropped") || m.includes("didn't reach the minimum");
  const b = [];
  if (j.review_path) {
    b.push(`<button class="small primary use-kept" data-id="${j.id}" title="Replace the original with the new file that was kept for review">Use it anyway</button>`);
    b.push(`<button class="small discard-kept" data-id="${j.id}" title="Delete the kept file">Discard</button>`);
  } else if (picture && j.kind !== "fix") {
    b.push(`<button class="small convert-anyway" data-id="${j.id}" title="Queue it again and convert without the picture check">Convert anyway</button>`);
  }
  return b.length ? `<div class="job-actions">${b.join("")}</div>` : "";
}
function jobResult(j) {
  return jobResultText(j) + jobActions(j);
}
function jobResultText(j) {
  const msg = esc(j.message || "");
  if (j.status === "done" && j.kind === "fix" && j.old_size && j.new_size && j.new_size > j.old_size) {
    return `<div>${gb(j.old_size)} → ${gb(j.new_size)}</div><div class="muted" style="font-size:12px">${msg}</div>`;
  }
  if (j.status === "done" && j.kind !== "repair" && j.old_size && j.new_size) {
    const saved = j.old_size - j.new_size, pct = Math.round((saved / j.old_size) * 100);
    return `<div><b>${gb(j.old_size)}</b> → <b style="color:var(--ok)">${gb(j.new_size)}</b></div>
      <div class="muted" style="font-size:12px">Saved ${gb(saved)} · ${pct}% smaller${j.quality ? ` · ${esc(j.quality)}` : ""}</div>`;
  }
  if (j.status === "skipped" && j.old_size && j.new_size) {
    return `<div>${gb(j.old_size)} → ${gb(j.new_size)}</div><div class="muted" style="font-size:12px">${msg}${j.quality && !msg.includes("quality") ? ` · ${esc(j.quality)}` : ""}</div>`;
  }
  if (j.status === "running") {
    if (msg.startsWith("Paused")) return `<span class="muted" style="font-size:12px">${msg}</span>`;
    return `<div>${j.old_size ? gb(j.old_size) : ""}</div>${msg ? `<div class="muted" style="font-size:12px">${msg}</div>` : ""}`;
  }
  if (j.status === "queued") return j.old_size ? `<span class="muted">${gb(j.old_size)}</span>` : "";
  if (j.status === "failed") return `<div class="fail-msg">${msg.replace(/\n/g, "<br>") || "Failed without a reason; check the container log"}</div>`;
  return msg;
}
// 0.9.8: open a file in VLC (or another player that opens .xspf playlists), streamed from the NAS with every track.
// compare: the original from the backup folder comes second in the playlist, to switch between them.
function vlcLinks(fileId, backup) {
  return `<a class="button small" href="/api/files/${fileId}/vlc.xspf" title="Downloads a small playlist: open it with VLC. The file streams from the NAS, with every audio and subtitle track">▶ Play in VLC</a>` +
    (backup ? `<a class="button small" href="/api/files/${fileId}/vlc.xspf?compare=1" title="A playlist with the conversion, then the original from the backup folder: switch between them in VLC (Next/Previous) at the same moment">Compare with the original in VLC</a>` : "");
}
let jobsLoading = false;
const openJobs = new Set();
const jobsById = new Map();  // the last jobs list, for the timeline's buttons
const timelineKey = new Map();  // job id -> last events seen, so an unchanged timeline isn't redrawn
function tlTime(at) {
  return new Date(at * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit" });
}
async function loadTimeline(id) {
  const ev = await api(`/api/jobs/${id}/events`);
  const key = ev.length + ":" + (ev.length ? ev[ev.length - 1].at + ev[ev.length - 1].text : "");
  const el = $(`#tl-${id}`);
  if (!el) return;
  if (timelineKey.get(id) === key && el.dataset.filled) return;  // nothing new: leave the picture alone
  let html = ev.length ? ev.map((e) => `<div class="tl ${e.level}"><span class="when">${tlTime(e.at)}</span><span>${esc(e.text).replace(/\n/g, "<br>")}</span></div>`).join("")
    : `<span class="muted">No timeline for this job (it ran before Nativarr 0.7.6).</span>`;
  if (ev.some((e) => e.text.includes("worst sample's frame"))) {
    html += `<figure class="qpic"><img src="/api/jobs/${id}/compare.jpg?v=${ev.length}" alt="Converted frame next to the original" onerror="this.parentElement.remove()">
      <figcaption>Worst sample: <b>converted</b> (left) and <b>original</b> (right). If they look the same, the check misjudged it; if not, the conversion really changed the picture there.</figcaption></figure>`;
  }
  const job = jobsById.get(id) || {};
  const play = job.status === "done" && job.file_id
    ? `${vlcLinks(job.file_id, !!job.backup_path)}` : "";
  if (ev.length) html += `<div class="tl-actions"><button class="small copy-tl" data-id="${id}">Copy details</button>${play}<span class="muted">Copies this timeline as text, to paste into a bug report or a chat</span></div>`;
  timelineKey.set(id, key);
  el.innerHTML = html; el.dataset.filled = "1";
  el.querySelector(".copy-tl")?.addEventListener("click", (e) => run(async () => {
    e.stopPropagation();
    const row = $(`#job-table .jobrow[data-jid="${id}"]`);
    const head = row ? row.querySelector(".name").innerText.replace(/^[▾▸]\s*/, "") + " | " + row.children[3].innerText : `Job ${id}`;
    const text = [`Nativarr ${window.NATIVARR_VERSION || ""} | job ${id} | ${head.replace(/\n+/g, " | ")}`]
      .concat(ev.map((x) => `${tlTime(x.at)}  ${x.level !== "info" ? "[" + x.level + "] " : ""}${x.text}`)).join("\n");
    await copyText(text); toast("Copied the timeline");
  }));
}
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return; } catch (_) { /* not a secure page (plain http): fall back */ }
  const ta = document.createElement("textarea");
  ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0"; document.body.appendChild(ta);
  ta.select(); document.execCommand("copy"); ta.remove();
}
async function loadJobs(quiet) {
  if (jobsLoading) return; jobsLoading = true;
  try {
    const jobs = await api("/api/jobs");
    jobsById.clear(); for (const j of jobs) jobsById.set(j.id, j);
    // Keep open timelines as they are (picture included) while the rows around them are redrawn: no flicker.
    const kept = new Map();
    openJobs.forEach((id) => { const el = $(`#tl-${id}`); if (el?.dataset.filled) kept.set(id, el); });
    $("#job-table tbody").innerHTML = jobs.map((j) => `<tr class="jobrow" data-jid="${j.id}" title="Click for this job's timeline">
      <td class="name"><div class="f">${openJobs.has(j.id) ? "▾" : "▸"} ${esc(j.path.split("/").pop())}</div><div class="d">${{ repair: "Repair (no re-encode)", fix: "Re-encode for direct play" }[j.kind] || "Convert to HEVC"}${j.worker_name && j.status !== "queued" ? ` · on ${esc(j.worker_name)}` : ""}${j.origin === "auto" ? " · automatic (new file)" : ""}</div></td>
      <td>${(j.status === "running" && (j.message || "").startsWith("Paused")) ? `<span class="pill warning">paused</span>` : `<span class="pill ${j.status}">${j.status}</span>`}</td>
      <td>${j.status === "running" ? `<div class="bar"><div style="width:${j.progress}%"></div></div><span class="muted">${j.progress.toFixed(0)}%</span>` : ""}</td>
      <td>${jobResult(j)}</td>
      <td>${j.status === "queued" || j.status === "running" ? `<button class="small cancel" data-id="${j.id}">Cancel</button>` : ""}</td></tr>
      ${openJobs.has(j.id) ? `<tr class="timeline-row"><td colspan="5"><div class="timeline" id="tl-${j.id}"><span class="muted">Loading…</span></div></td></tr>` : ""}`).join("")
      || `<tr><td colspan="5" class="muted">The queue is empty. Pick files in Library, or queue every candidate above.</td></tr>`;
    kept.forEach((el, id) => { const fresh = $(`#tl-${id}`); if (fresh) fresh.replaceWith(el); });
    $$("#job-table .use-kept").forEach((b) => b.addEventListener("click", (e) => run(async () => {
      e.stopPropagation();
      if (!confirm("Replace the original with the kept file? The original is replaced (a copy goes to the backup folder, if one is set in Settings).")) return;
      await api(`/api/jobs/${b.dataset.id}/use-kept`, { method: "POST" }); toast("Using the kept file"); loadJobs();
    })));
    $$("#job-table .discard-kept").forEach((b) => b.addEventListener("click", (e) => run(async () => {
      e.stopPropagation();
      if (!confirm("Delete the kept file? The original stays as it is.")) return;
      await api(`/api/jobs/${b.dataset.id}/discard-kept`, { method: "POST" }); loadJobs();
    })));
    $$("#job-table .convert-anyway").forEach((b) => b.addEventListener("click", (e) => run(async () => {
      e.stopPropagation();
      if (!confirm("Convert this file again without the picture check? The original is replaced if the result is smaller and plays.")) return;
      const r = await api(`/api/jobs/${b.dataset.id}/convert-anyway`, { method: "POST" });
      toast(r.added ? "Queued" : "Already queued"); loadJobs();
    })));
    $$("#job-table .cancel").forEach((b) => b.addEventListener("click", (e) => run(async () => { e.stopPropagation(); await api(`/api/jobs/${b.dataset.id}/cancel`, { method: "POST" }); loadJobs(); })));
    $$("#job-table .jobrow").forEach((r) => r.addEventListener("click", (e) => {
      if (e.target.closest("button")) return;
      const id = +r.dataset.jid; openJobs.has(id) ? openJobs.delete(id) : openJobs.add(id); loadJobs(true);
    }));
    openJobs.forEach((id) => loadTimeline(id));
    if (!quiet) pollStatus();
  } finally { jobsLoading = false; }
}
$("#queue-all").addEventListener("click", () => run(async () => {
  if (!confirm("Queue every space-saving candidate? Originals are replaced only after the new file passes checks.")) return;
  const r = await api("/api/jobs", { method: "POST", body: { all_candidates: true } }); toast(`${r.added} added`); loadJobs();
}));
$("#pause-btn").addEventListener("click", () => run(async () => { await api($("#pause-btn").dataset.paused ? "/api/queue/resume" : "/api/queue/pause", { method: "POST" }); pollStatus(); }));
$("#clear-btn").addEventListener("click", () => run(async () => { await api("/api/jobs/finished", { method: "DELETE" }); loadJobs(); }));

// ------------------------------------------------------------------ remote workers
let workerToken = "";
function since(ts) {
  const s = Math.max(0, Date.now() / 1000 - (ts || 0));
  return s < 90 ? "just now" : s < 5400 ? `${Math.round(s / 60)} min ago` : s < 172800 ? `${Math.round(s / 3600)} h ago` : `${Math.round(s / 86400)} days ago`;
}
async function loadWorkers() {
  const r = await api("/api/workers");
  workerToken = r.token;
  $("#w-addr").textContent = location.origin;
  $("#w-root").textContent = r.media_root || "(add a library first)";
  if ($("#w-token").dataset.shown) $("#w-token").textContent = r.token;
  $("#nas-converts").checked = r.nas_converts_with_workers;
  $("#remote-intro").classList.toggle("hidden", r.workers.length > 0);
  $("#worker-list").innerHTML = r.workers.map((w) => {
    const job = w.job;
    const state = !w.online ? `Offline · last seen ${since(w.last_seen)}` : w.paused ? "Paused from here" : (w.status || "Online");
    return `<div class="worker">
      <div class="name"><span class="odot ${w.online ? "on" : ""}"></span>${esc(w.name)} <span class="muted" style="font-weight:400">${esc(w.platform || "")}</span>${w.paused ? ' <span class="pill warning">paused</span>' : ""}</div>
      <div class="acts">${w.paused ? `<button class="small" data-wact="resume" data-id="${esc(w.id)}">Resume</button>` : `<button class="small" data-wact="pause" data-id="${esc(w.id)}">Pause</button>`}
        <button class="small danger" data-wact="remove" data-id="${esc(w.id)}" data-name="${esc(w.name)}">Remove</button></div>
      <div class="muted">${esc((w.hardware || []).join(", ") || "Hardware unknown")} · v${esc(w.version || "?")}${workerBehind(w.version)
        ? ` · <a class="update-link" href="https://github.com/WebDevHero2010/nativarr/releases/latest/download/Nativarr-Worker-Setup.exe" title="This worker is older than the NAS (v${esc(NAS_VERSION())}). Run the new Setup on that computer: it upgrades in place and keeps its settings.">Update available: download Setup</a>` : ""}</div>
      <div>${job && w.online ? `<span class="bar"><div style="width:${job.progress}%"></div></span>${job.progress.toFixed(0)}% · ${esc(job.path.split("/").pop())}` : `<span class="muted">${esc(state)}</span>`}
        ${w.done ? `<span class="muted"> · ${num(w.done)} converted, ${gb(w.saved)} saved</span>` : ""}</div>
    </div>`;
  }).join("");
  $$("#worker-list [data-wact]").forEach((b) => b.addEventListener("click", () => run(async () => {
    const { wact, id, name } = b.dataset;
    if (wact === "remove") {
      if (!confirm(`Remove ${name}? A file it's converting goes back in the queue. If the worker is still running, it reconnects and shows up again.`)) return;
      await api(`/api/workers/${encodeURIComponent(id)}`, { method: "DELETE" });
    } else await api(`/api/workers/${encodeURIComponent(id)}/${wact}`, { method: "POST" });
    loadWorkers(); loadJobs(true);
  })));
}
$("#add-worker-btn").addEventListener("click", () => { $("#add-worker").classList.toggle("hidden"); loadWorkers(); });
$("#w-token-show").addEventListener("click", () => {
  const el = $("#w-token"), shown = !el.dataset.shown;
  el.dataset.shown = shown ? "1" : ""; el.textContent = shown ? workerToken : "••••••••••••";
  $("#w-token-show").textContent = shown ? "Hide" : "Show";
});
$("#w-token-new").addEventListener("click", () => run(async () => {
  if (!confirm("Make a new worker token? Workers using the old one stop until you paste the new token into them.")) return;
  workerToken = (await api("/api/workers/token", { method: "POST" })).token;
  $("#w-token").dataset.shown = "1"; $("#w-token").textContent = workerToken; $("#w-token-show").textContent = "Hide";
  toast("New token made. Paste it into your workers.");
}));
$$("#add-worker [data-copy]").forEach((b) => b.addEventListener("click", () => run(async () => {
  const text = b.dataset.copy === "w-token" ? workerToken : $("#" + b.dataset.copy).textContent;
  try { await navigator.clipboard.writeText(text); toast("Copied"); }
  catch { // clipboard needs https; fall back to selecting the text
    const el = $("#" + b.dataset.copy); el.textContent = text; el.dataset.shown = b.dataset.copy === "w-token" ? "1" : "";
    getSelection().selectAllChildren(el); toast("Press Ctrl+C to copy");
  }
})));
$("#nas-converts").addEventListener("change", (e) => run(async () => {
  await api("/api/workers/settings", { method: "PUT", body: { nas_converts_with_workers: e.target.checked } });
  toast(e.target.checked ? "The NAS keeps converting alongside workers" : "The NAS leaves conversions to online workers");
}));

// ------------------------------------------------------------------ playback history
const DECISION = { "direct play": ["ok", "Direct play"], copy: ["info", "Direct stream"], transcode: ["transcode", "Transcode"] };
function decisionPill(d) { const [cls, label] = DECISION[d] || ["info", d || "?"]; return `<span class="pill ${cls}">${esc(label)}</span>`; }
function ago(ts) {
  const s = Date.now() / 1000 - ts;
  if (s < 90) return "just now";
  if (s < 3600) return Math.round(s / 60) + " min ago";
  const d = new Date(ts * 1000);
  return s < 86400 ? d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) : d.toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}
async function loadPlayback() {
  const d = await api("/api/playback?limit=200&transcodes_only=" + $("#pb-transcodes").checked);
  const w = d.watching;
  $("#pb-status").textContent = w.error ? "⚠ " + w.error : w.last_poll ? `Last checked ${ago(w.last_poll)} · ${w.watching} playing now` : "Waiting for the first check (Plex must be connected)";
  $("#pb-table tbody").innerHTML = d.events.map((e) => `<tr>
      <td class="poster-col">${e.file_id ? `<a href="#" class="poster" data-id="${e.file_id}" tabindex="-1">${posterImg(e.file_id)}</a>` : ""}</td>
      <td class="name"><div class="f">${esc(e.title || e.path.split("/").pop())}</div><div class="d">${esc(e.path.split("/").pop())}</div></td>
      <td style="white-space:nowrap">${esc(ago(e.at))}</td>
      <td>${esc(e.player || "")}${e.user ? `<div class="d muted">${esc(e.user)}</div>` : ""}</td>
      <td>${decisionPill(e.video)}</td><td>${decisionPill(e.audio)}</td>
      <td>${e.current_status ? `<span class="pill ${e.current_status}">${STATUS_LABEL[e.current_status] || e.current_status}</span>` : ""}</td></tr>`).join("")
    || `<tr><td colspan="7" class="muted">No plays recorded yet. Play something on Plex and it shows up here within 30 seconds.</td></tr>`;
  $$("#pb-table a[data-id]").forEach((a) => a.addEventListener("click", (ev) => { ev.preventDefault(); showDetail(a.dataset.id); }));
}
$("#pb-transcodes").addEventListener("change", loadPlayback);

// ------------------------------------------------------------------ settings
let settings = null;
function libLine(l = { path: "", type: "movies" }) {
  const div = document.createElement("div"); div.className = "libline";
  div.innerHTML = `<input class="lp" value="${esc(l.path)}" placeholder="/media/Movies">${l.plex_section ? `<span class="pill ok" title="Linked to Plex library ${esc(l.plex_section)}">Plex ✓</span>` : ""}<select class="lt"><option value="movies">Movies</option><option value="tv">TV shows</option></select><select class="lc" title="What's in it, for the encode settings"><option value="auto">Auto (Plex, year, names)</option><option value="animation">Animation (classic or digital by year)</option><option value="animation_classic">Classic animation (grainy)</option><option value="animation_digital">Digital animation</option><option value="live">Live action</option></select><button type="button" class="small rm">Remove</button>`;
  $(".lt", div).value = l.type; $(".lc", div).value = l.content || "auto"; div.dataset.section = l.plex_section || "";
  $(".rm", div).addEventListener("click", () => div.remove());
  $("#libs").appendChild(div);
}
function mapLine(m = { plex: "", local: "" }) {
  const div = document.createElement("div"); div.className = "mapline";
  div.innerHTML = `<input class="mp" value="${esc(m.plex)}" placeholder="Plex path: /volume1/video"><span>→</span><input class="ml" value="${esc(m.local)}" placeholder="Here: /media"><button type="button" class="small rm">Remove</button>`;
  $(".rm", div).addEventListener("click", () => div.remove());
  $("#maps").appendChild(div);
}
async function loadLog() {
  const items = await api("/api/log?" + new URLSearchParams({ level: $("#log-level").value, q: $("#log-q").value, limit: 300 }));
  $("#log-list").innerHTML = items.map((x) => `<div class="tl ${x.level}"><span class="when">${new Date(x.at * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit" })}</span><span><b>${esc(x.source)}</b> ${esc(x.text).replace(/\n/g, "<br>")}</span></div>`).join("")
    || `<span class="muted">Nothing logged at this level since Nativarr started.</span>`;
}
$("#log-refresh").addEventListener("click", () => run(loadLog));
$("#log-level").addEventListener("change", () => run(loadLog));
let logTimer;
$("#log-q").addEventListener("input", () => { clearTimeout(logTimer); logTimer = setTimeout(() => run(loadLog), 300); });
async function loadSettings() {
  loadLog();
  const [s, profiles, st] = await Promise.all([api("/api/settings"), api("/api/profiles"), api("/api/status")]);
  settings = s;
  $("#profile-select").innerHTML = profiles.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("");
  const form = $("#settings-form");
  for (const el of form.elements) {
    if (!el.name || !(el.name in s)) continue;
    if (el.type === "checkbox") el.checked = !!s[el.name]; else el.value = s[el.name];
  }
  $("#libs").innerHTML = ""; s.libraries.forEach(libLine);
  workerHours();
  $("#maps").innerHTML = ""; s.path_mappings.forEach(mapLine);
  $("#hook-url").textContent = location.origin + "/api/hooks/new-files";
  const nf = st.new_files || {};
  $("#new-files-status").textContent = nf.last_check ? `Last check ${ago(nf.last_check)}: ${nf.last_found} new or changed file${nf.last_found === 1 ? "" : "s"}.` : "";
  const av = st.worker.encoders_available || [];
  const hw = st.worker.hardware || [];
  $("#enc-available").textContent = av.length
    ? "Working on this system: " + av.map((e) => ENCODER_LABEL[e] || e).join(", ") + (hw.length ? ` (${hw.join(", ")})` : " (no GPU found)")
    : "Checking which encoders work…";
}
function collect() {
  const form = $("#settings-form"), out = {};
  for (const el of form.elements) {
    if (!el.name) continue;
    out[el.name] = el.type === "checkbox" ? el.checked : el.type === "number" ? Number(el.value) : el.value;
  }
  out.libraries = $$("#libs .libline").map((d) => ({ path: $(".lp", d).value.trim(), type: $(".lt", d).value, content: $(".lc", d).value, plex_section: d.dataset.section || null })).filter((l) => l.path);
  out.path_mappings = $$("#maps .mapline").map((d) => ({ plex: $(".mp", d).value.trim(), local: $(".ml", d).value.trim() })).filter((m) => m.plex && m.local);
  return out;
}
$("#settings-form").addEventListener("submit", (e) => { e.preventDefault(); run(async () => {
  await api("/api/settings", { method: "PUT", body: collect() });
  $("#save-msg").textContent = "Saved"; setTimeout(() => ($("#save-msg").textContent = ""), 2500); loadSettings();
}); });
$("#add-map").addEventListener("click", () => mapLine());
function workerHours() { $("#worker-hours").classList.toggle("hidden", $("[name=worker_schedule]").value !== "custom"); }
$("[name=worker_schedule]").addEventListener("change", workerHours);
$("#backup-suggest").addEventListener("click", () => {
  const first = $$("#libs .lp").map((i) => i.value.trim()).find(Boolean);
  if (!first) { toast("Add a library first"); return; }
  const parent = first.replace(/[\\/]+$/, "").replace(/[\\/][^\\/]*$/, "") || "/media";
  $("[name=backup_dir]").value = parent + "/.nativarr-backup";
  toast("Suggested. Save settings to use it.");
});
$("#notify-test").addEventListener("click", () => run(async () => {
  await api("/api/settings", { method: "PUT", body: collect() });
  $("#notify-result").textContent = "Sending…";
  try {
    const r = await api("/api/notify/test", { method: "POST" });
    $("#notify-result").textContent = "Sent to " + r.sent.join(", ") + ". Check that it arrived.";
  } catch (e) { $("#notify-result").textContent = e.message; }
}));
$("#plex-test").addEventListener("click", () => run(async () => {
  const c = collect(); $("#plex-result").textContent = "Testing…";
  try {
    const r = await api("/api/plex/test", { method: "POST", body: { plex_url: c.plex_url, plex_token: c.plex_token } });
    $("#plex-result").textContent = `Connected to Plex ${r.version}. Libraries: ${r.sections.map((s) => s.title).join(", ")}. Save settings to keep this.`;
  } catch (e) { $("#plex-result").textContent = e.message; }
}));
$("#plex-import").addEventListener("click", () => run(async () => {
  await api("/api/settings", { method: "PUT", body: collect() });
  const r = await api("/api/plex/import", { method: "POST" });
  const lib = (n) => `${n} librar${n === 1 ? "y" : "ies"}`;
  let msg = [r.linked.length ? `Linked ${lib(r.linked.length)} you already had to Plex.` : "",
             r.added.length ? `Added ${lib(r.added.length)} from Plex.` : "",
             !r.linked.length && !r.added.length ? "No Plex movie or TV libraries matched a folder here." : ""].join(" ").trim();
  if (r.missing.length) msg += ` Not found here: ${r.missing.map((m) => m.local).join(", ")}. Add a path mapping, then try again.`;
  toast(msg); loadSettings();
}));

// folder picker
let pickPath = "/";
async function browse(path) {
  const d = await api("/api/browse?path=" + encodeURIComponent(path));
  pickPath = d.path; $("#picker-path").textContent = d.path;
  $("#picker-list").innerHTML = (d.parent ? `<li data-p="${esc(d.parent)}">⬆ Up</li>` : "") + d.dirs.map((x) => `<li data-p="${esc((d.path === "/" ? "" : d.path) + "/" + x)}">📁 ${esc(x)}</li>`).join("");
  $$("#picker-list li").forEach((li) => li.addEventListener("click", () => run(() => browse(li.dataset.p))));
}
$("#add-lib").addEventListener("click", () => run(async () => { await browse("/media").catch(() => browse("/")); $("#picker").showModal(); }));
$("#picker-ok").addEventListener("click", () => { libLine({ path: pickPath, type: $("#picker-type").value }); $("#picker").close(); toast("Folder added. Save settings to keep it."); });
$("#picker-cancel").addEventListener("click", () => $("#picker").close());

// ------------------------------------------------------------------ start
window.addEventListener("hashchange", () => { const t = location.hash.slice(1); if (t && t !== current && $("#" + t)) show(t); });
pollStatus();
show(location.hash.slice(1) || "overview");
