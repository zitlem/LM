"use strict";

const $ = (id) => document.getElementById(id);
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const C = {
  ok: css("--ok"), low: css("--low"), high: css("--high"), warn: css("--warn"),
  line: css("--line"), muted: css("--muted"), text: css("--text"), accent: css("--accent"),
};

const CH_NAMES = { 1: ["M"], 2: ["L", "R"], 5: ["L", "R", "C", "Ls", "Rs"], 6: ["L", "R", "C", "LFE", "Ls", "Rs"] };
const BAR_MAX = 3;
let BAR_MIN = -60;
let histFloor = 0; // 0 = follow the target
const FALL_DB_PER_S = 20 / 1.7; // IEC 60268-10 type I return
const HOLD_S = 2;

let last = null;          // latest frame from the server
let history = [];         // [t, Mmax, S, TPmax] per second
let histRange = 600;
let bars = [];            // per-channel display state {level, hold, holdT}
let presetId = null;

// ---------- canvas helpers ----------
function fit(canvas) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  return [ctx, w, h];
}

const fmt = (v, d = 1) => (v === null || v === undefined ? "–" : v.toFixed(d));
const preset = () => last?.preset || { target: -23, tolerance: 1, max_tp: -1 };

function loudClass(v) {
  if (v === null || v === undefined) return "";
  const p = preset();
  if (v > p.target + p.tolerance) return "high";
  if (v < p.target - p.tolerance) return "low";
  return "ok";
}

function duration(s) {
  s = Math.floor(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(sec).padStart(2, "0");
}

// ---------- connection ----------
function connect() {
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "history") history = msg.rows;
    else if (msg.type === "frame") onFrame(msg);
  };
  ws.onclose = () => {
    setHeader({ status: "disconnected" });
    setTimeout(connect, 1500);
  };
}

function onFrame(f) {
  last = f;
  if (f.floors) { // shared by everyone, set on the server
    if (f.floors.bar !== BAR_MIN) bars = [];
    ({ bar: BAR_MIN, hist: histFloor, spec: specFloor } = f.floors);
  }
  const r = f.reading;
  if (presetId !== f.preset.id) fillPresets(f.presets, f.preset.id);

  // one history row per second, built client-side between server pushes
  if (r && f.recording !== false) {
    const sec = Math.floor(f.t);
    const tp = Math.max(...r.true_peak.filter((v) => v !== null), -Infinity);
    let row = history[history.length - 1];
    if (!row || row[0] !== sec) {
      row = [sec, null, null, null];
      history.push(row);
      if (history.length > 86400) history.splice(0, history.length - 86400);
    }
    if (r.momentary !== null) row[1] = row[1] === null ? r.momentary : Math.max(row[1], r.momentary);
    row[2] = r.short_term;
    if (isFinite(tp)) row[3] = row[3] === null ? tp : Math.max(row[3], tp);
  }

  setHeader(f.source);
  setAlarms(f);
  setReadout(r);
}

function setHeader(s) {
  const dot = $("dot");
  if (!s) {
    dot.className = "dot";
    $("src-name").textContent = "No source";
    $("src-meta").textContent = "Choose a stream or device to start";
    return;
  }
  const status = s.status;
  dot.className = "dot " + (status === "live" ? "live" : status === "reconnecting" || status === "disconnected" ? "bad" : "wait");
  if (s.config) {
    const c = s.config;
    $("src-name").textContent =
      c.kind === "device" ? "Device: " + (s.device_name && s.device_name !== c.target ? `${s.device_name} (matches "${c.target}")` : c.target) :
      c.kind === "ingest" ? "WebSocket ingest · /ingest" :
      c.kind === "ws" ? "WebSocket · " + c.target :
      c.kind === "socketio" ? (c.join_event === "join_audio_stream_hq" ? "STT server (full quality) · " : "STT server · ") + c.target :
      c.kind === "push" ? `Encoder push · ${c.protocol.toUpperCase()} :${c.port || (c.protocol === "srt" ? 9000 : 1935)}` +
        (c.protocol === "rtmp" ? "/" + c.target : "") : c.target;
    $("src-name").title = s.config.target;
  }
  const parts = [status === "disconnected" ? "meter server unreachable" : status];
  if (s.sample_rate) parts.push(`${s.sample_rate / 1000} kHz · ${s.channels} ch`);
  if (s.connected_since) parts.push("up " + duration(Date.now() / 1000 - s.connected_since));
  if (s.restarts) parts.push(s.restarts + " reconnects");
  if (s.level) {
    const p = s.level.music_prob;
    parts.push(p !== null && p !== undefined ? `music ${Math.round(p * 100)}%` : s.level.audio_type ? s.level.audio_type.toLowerCase() : "");
  }
  if (status !== "live" && s.error) parts.push(s.error);
  $("src-meta").textContent = parts.join(" · ");
}

function setAlarms(f) {
  const out = [];
  const r = f.reading, p = f.preset;
  const kind = f.source?.config?.kind;
  const waiting = f.source?.status === "waiting";
  if (waiting) out.push(["amber",
    kind === "push" ? "WAITING FOR ENCODER — start streaming on the ATEM" :
    kind === "device" ? `WAITING FOR DEVICE — connect "${f.source.config.target}"` :
    kind === "socketio" ? "CONNECTED TO STT — no audio yet (is transcription running?)" : "WAITING FOR SENDER on /ingest"]);
  else if (f.alarms.no_signal) out.push(["red", "NO SIGNAL — stream down"]);
  if (f.alarms.silence) out.push(["amber", "SILENCE"]);
  if (f.alarms.true_peak) out.push(["red", `TRUE PEAK OVER ${p.max_tp} dBTP`]);
  if (r && p.max_short_term && r.max_short_term !== null && r.max_short_term > p.max_short_term)
    out.push(["red", `SHORT-TERM OVER ${p.max_short_term} LUFS`]);
  const html = out.map(([c, t]) => `<div class="alarm ${c}">${t}</div>`).join("");
  if ($("alarms").innerHTML !== html) $("alarms").innerHTML = html;
}

function setReadout(r) {
  const p = preset();
  const set = (id, v, d = 1, cls = "") => {
    const el = $(id);
    el.textContent = fmt(v, d);
    el.className = cls;
  };
  if (!r) {
    for (const id of ["v-i", "v-s", "v-m", "v-lra", "v-tp", "v-maxs", "v-maxm", "v-corr", "v-dur"]) $(id).textContent = "–";
    $("v-dev").textContent = `target ${p.target} LUFS ±${p.tolerance}`;
    return;
  }
  set("v-i", r.integrated, 1, loudClass(r.integrated));
  set("v-s", r.short_term, 1, loudClass(r.short_term));
  set("v-m", r.momentary, 1);
  set("v-lra", r.lra, 1);
  set("v-tp", r.true_peak_max, 1, r.true_peak_max !== null && r.true_peak_max > p.max_tp ? "high" : "");
  set("v-maxs", r.max_short_term, 1);
  set("v-maxm", r.max_momentary, 1);
  set("v-corr", r.correlation, 2, r.correlation !== null && r.correlation < 0 ? "high" : "");
  $("v-dur").textContent = duration(r.duration);
  const dev = r.integrated === null ? "" : ` · ${r.integrated - p.target >= 0 ? "+" : ""}${(r.integrated - p.target).toFixed(1)} LU`;
  $("v-dev").textContent = `${p.name}: target ${p.target} LUFS ±${p.tolerance}, max ${p.max_tp} dBTP${dev}`;
}

// ---------- drawing ----------
function drawBars(dt) {
  const [ctx, w, h] = fit($("bars"));
  const r = last?.reading;
  const n = r ? r.channels : 2;
  const names = CH_NAMES[n] || Array.from({ length: n }, (_, i) => String(i + 1));
  const maxTp = preset().max_tp;
  while (bars.length < n) bars.push({ level: BAR_MIN, hold: BAR_MIN, holdT: 0 });
  bars.length = n;

  const top = 6, bottom = h - 34, scaleW = 26;
  const y = (db) => top + (1 - (Math.max(BAR_MIN, Math.min(BAR_MAX, db)) - BAR_MIN) / (BAR_MAX - BAR_MIN)) * (bottom - top);
  ctx.font = "10px ui-sans-serif, sans-serif";
  ctx.fillStyle = C.muted;
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (const db of [3, 0, -3, -6, -10, -15, -20, -30, -40, -50, -60, -70, -80, -90].filter((v) => v >= BAR_MIN)) {
    ctx.fillText(db > 0 ? "+" + db : db, scaleW - 4, y(db));
    ctx.fillStyle = C.line;
    ctx.fillRect(scaleW, Math.round(y(db)), w - scaleW, 1);
    ctx.fillStyle = C.muted;
  }

  const plotLeft = scaleW + 6, plotWidth = w - plotLeft - 6;
  const laneWidth = plotWidth / n, bw = Math.min(20, laneWidth * 0.55);
  const now = performance.now() / 1000;
  ctx.textAlign = "center";
  for (let i = 0; i < n; i++) {
    const b = bars[i];
    const v = r?.true_peak[i] ?? BAR_MIN;
    b.level = Math.max(v, b.level - FALL_DB_PER_S * dt, BAR_MIN);
    if (v >= b.hold || now - b.holdT > HOLD_S) { b.hold = Math.max(v, BAR_MIN); b.holdT = now; }

    const x = plotLeft + i * laneWidth + (laneWidth - bw) / 2;
    ctx.fillStyle = "#0b0d10";
    ctx.fillRect(x, top, bw, bottom - top);
    const grad = ctx.createLinearGradient(0, bottom, 0, top);
    const stop = (db) => (db - BAR_MIN) / (BAR_MAX - BAR_MIN);
    grad.addColorStop(0, C.ok);
    grad.addColorStop(stop(-10), C.ok);
    grad.addColorStop(stop(-6), C.warn);
    grad.addColorStop(stop(maxTp), C.warn);
    grad.addColorStop(Math.min(1, stop(maxTp) + 0.001), C.high);
    grad.addColorStop(1, C.high);
    ctx.fillStyle = grad;
    ctx.fillRect(x, y(b.level), bw, bottom - y(b.level));
    ctx.fillStyle = b.hold > maxTp ? C.high : C.text;
    ctx.fillRect(x, y(b.hold) - 1, bw, 2);

    ctx.fillStyle = C.muted;
    ctx.fillText(names[i], x + bw / 2, bottom + 10);
    const mx = r?.true_peak_max_ch?.[i];
    ctx.fillStyle = mx !== null && mx !== undefined && mx > maxTp ? C.high : C.text;
    ctx.fillText(fmt(mx), x + bw / 2, bottom + 24);
  }
  ctx.strokeStyle = C.high;
  ctx.setLineDash([3, 3]);
  ctx.beginPath();
  ctx.moveTo(scaleW, y(maxTp) + 0.5);
  ctx.lineTo(w, y(maxTp) + 0.5);
  ctx.stroke();
  ctx.setLineDash([]);
}

function drawLoudBar() {
  // same LUFS range as the History graph
  const [ctx, w, h] = fit($("loudbar"));
  const r = last?.reading, p = preset();
  const lo = histFloor || p.target - 24, hi = p.target + 12, top = 6, bottom = h - 18;
  const y = (lu) => top + (1 - (Math.max(lo, Math.min(hi, lu)) - lo) / (hi - lo)) * (bottom - top);
  ctx.font = "10px ui-sans-serif, sans-serif";
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  ctx.fillStyle = C.muted;
  for (let l = Math.ceil(lo / 6) * 6; l <= hi; l += 6) ctx.fillText(l, 24, y(l));
  ctx.fillStyle = "rgba(62,207,110,.12)";
  ctx.fillRect(28, y(p.target + p.tolerance), w - 28, y(p.target - p.tolerance) - y(p.target + p.tolerance));

  const cols = [["M", r?.momentary], ["S", r?.short_term]];
  const bw = (w - 28 - 18) / 2;
  ctx.textAlign = "center";
  cols.forEach(([name, v], i) => {
    const x = 28 + 6 + i * (bw + 6);
    ctx.fillStyle = "#0b0d10";
    ctx.fillRect(x, top, bw, bottom - top);
    if (v !== null && v !== undefined) {
      const lu = v - p.target;
      ctx.fillStyle = lu > p.tolerance ? C.high : lu < -p.tolerance ? C.low : C.ok;
      ctx.fillRect(x, y(v), bw, bottom - y(v));
    }
    ctx.fillStyle = C.muted;
    ctx.fillText(name, x + bw / 2, bottom + 10);
  });
  ctx.fillStyle = C.text;
  ctx.fillRect(28, Math.round(y(p.target)), w - 28, 1);
}

function drawHistory() {
  const [ctx, w, h] = fit($("history"));
  const p = preset();
  const left = 34, right = w - 4, top = 6, bottom = h - 18;
  const lo = histFloor || p.target - 24, hi = p.target + 12;
  const now = last ? last.t : Date.now() / 1000;
  const t0 = now - histRange;
  const x = (t) => left + ((t - t0) / histRange) * (right - left);
  const y = (l) => top + (1 - (Math.max(lo, Math.min(hi, l)) - lo) / (hi - lo)) * (bottom - top);

  ctx.font = "10px ui-sans-serif, sans-serif";
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (let l = Math.ceil(lo / 6) * 6; l <= hi; l += 6) {
    ctx.fillStyle = C.line;
    ctx.fillRect(left, Math.round(y(l)), right - left, 1);
    ctx.fillStyle = C.muted;
    ctx.fillText(l, left - 4, y(l));
  }
  ctx.fillStyle = "rgba(62,207,110,.12)";
  ctx.fillRect(left, y(p.target + p.tolerance), right - left, y(p.target - p.tolerance) - y(p.target + p.tolerance));
  ctx.fillStyle = C.ok;
  ctx.fillRect(left, Math.round(y(p.target)), right - left, 1);

  // time labels
  ctx.fillStyle = C.muted;
  for (let i = 0; i <= 4; i++) {
    ctx.textAlign = i === 0 ? "left" : i === 4 ? "right" : "center";
    const t = t0 + (histRange * i) / 4;
    const d = new Date(t * 1000);
    const label = histRange >= 3600 ? d.toTimeString().slice(0, 5) : d.toTimeString().slice(0, 8);
    ctx.fillText(label, x(t), bottom + 10);
  }

  const rows = history.filter((r) => r[0] >= t0);
  // bucket to at most one point per pixel column
  const step = Math.max(1, Math.ceil(rows.length / (right - left)));
  const pts = [];
  for (let i = 0; i < rows.length; i += step) {
    let m = null, s = null, tp = null;
    for (const r of rows.slice(i, i + step)) {
      if (r[1] !== null) m = m === null ? r[1] : Math.max(m, r[1]);
      if (r[2] !== null) s = s === null ? r[2] : Math.max(s, r[2]);
      if (r[3] !== null) tp = tp === null ? r[3] : Math.max(tp, r[3]);
    }
    pts.push([rows[i][0], m, s, tp]);
  }

  // momentary as a filled area, short-term as a line
  ctx.fillStyle = "rgba(197,210,228,.18)";
  for (const [t, m] of pts) {
    if (m === null) continue;
    ctx.fillRect(x(t), y(m), Math.max(1, (right - left) / histRange * step), bottom - y(m));
  }
  ctx.lineWidth = 1.5;
  ctx.strokeStyle = C.accent;
  ctx.beginPath();
  let pen = false, prev = 0;
  for (const [t, , s] of pts) {
    if (t - prev > Math.max(5, step * 3)) pen = false; // gap while not recording
    prev = t;
    if (s === null) { pen = false; continue; }
    pen ? ctx.lineTo(x(t), y(s)) : ctx.moveTo(x(t), y(s));
    pen = true;
  }
  ctx.stroke();
  // true-peak overs
  ctx.fillStyle = C.high;
  for (const [t, , , tp] of pts) if (tp !== null && tp > p.max_tp) ctx.fillRect(x(t), top, 2, 6);

  if (histX === null || histX < left || histX > right) return;
  let near = null;
  for (const pt of pts) if (!near || Math.abs(x(pt[0]) - histX) < Math.abs(x(near[0]) - histX)) near = pt;
  if (!near || Math.abs(x(near[0]) - histX) > 12) return;
  const [t, m, s, tp] = near;
  const text = `${new Date(t * 1000).toTimeString().slice(0, 8)}   S ${fmt(s)}   M ${fmt(m)} LUFS   TP ${fmt(tp)} dBTP`;
  ctx.fillStyle = C.muted;
  ctx.fillRect(Math.round(x(t)), top, 1, bottom - top);
  const tw = ctx.measureText(text).width + 12;
  const bx = Math.max(left, Math.min(right - tw, x(t) - tw / 2));
  ctx.fillStyle = "rgba(11,13,16,.92)";
  ctx.fillRect(bx, top, tw, 20);
  ctx.fillStyle = C.text;
  ctx.textAlign = "left";
  ctx.fillText(text, bx + 6, top + 10);
}

let histX = null; // pointer position over the History graph
for (const ev of ["pointermove", "pointerdown"]) $("history").addEventListener(ev, (e) => { histX = e.offsetX; });
$("history").addEventListener("pointerleave", (e) => { if (e.pointerType === "mouse") histX = null; });

let scopeGain = 1;
function drawScope() {
  const [ctx, w, h] = fit($("scope"));
  const r = last?.reading;
  const size = Math.min(w, h), cx = w / 2, cy = h / 2, rad = size / 2 - 6;
  ctx.strokeStyle = C.line;
  ctx.beginPath();
  ctx.moveTo(cx - rad, cy); ctx.lineTo(cx + rad, cy);
  ctx.moveTo(cx, cy - rad); ctx.lineTo(cx, cy + rad);
  ctx.moveTo(cx - rad * 0.7, cy - rad * 0.7); ctx.lineTo(cx + rad * 0.7, cy + rad * 0.7);
  ctx.moveTo(cx + rad * 0.7, cy - rad * 0.7); ctx.lineTo(cx - rad * 0.7, cy + rad * 0.7);
  ctx.stroke();
  ctx.fillStyle = C.muted;
  ctx.font = "10px ui-sans-serif, sans-serif";
  ctx.textAlign = "center";
  ctx.fillText("M", cx, cy - rad + 2);
  ctx.fillText("L", cx - rad * 0.74, cy - rad * 0.74);
  ctx.fillText("R", cx + rad * 0.74, cy - rad * 0.74);

  const pts = r?.vectorscope;
  if (pts && pts.length && pts[0].length >= 2) {
    let peak = 1e-4;
    for (const [l, rr] of pts) peak = Math.max(peak, Math.abs(l), Math.abs(rr));
    const target = 0.9 / peak / Math.SQRT2;
    scopeGain += (Math.min(target, 50) - scopeGain) * 0.1; // smooth auto-gain
    ctx.fillStyle = "rgba(62,207,110,.55)";
    for (const [l, rr] of pts) {
      const px = cx + (rr - l) * scopeGain * rad;
      const py = cy - (l + rr) * scopeGain * rad;
      ctx.fillRect(px, py, 1.5, 1.5);
    }
  }

  const [c2, w2, h2] = fit($("corr"));
  c2.fillStyle = "#0b0d10";
  c2.fillRect(0, 8, w2, h2 - 16);
  c2.fillStyle = C.muted;
  c2.font = "10px ui-sans-serif, sans-serif";
  c2.textBaseline = "middle";
  c2.textAlign = "left"; c2.fillText("-1", 2, h2 / 2);
  c2.textAlign = "right"; c2.fillText("+1", w2 - 2, h2 / 2);
  c2.fillStyle = C.line;
  c2.fillRect(w2 / 2, 8, 1, h2 - 16);
  const corr = r?.correlation;
  if (corr !== null && corr !== undefined) {
    const px = w2 / 2 + (corr * (w2 - 32)) / 2;
    c2.fillStyle = corr < 0 ? C.high : C.ok;
    c2.fillRect(Math.min(px, w2 / 2), 10, Math.abs(px - w2 / 2) || 2, h2 - 20);
  }
}

let specFloor = -90;

function drawSpectrum() {
  const [ctx, w, h] = fit($("spectrum"));
  const spec = last?.reading?.spectrum;
  const lo = specFloor, hi = 0, left = 28, bottom = h - 16, top = 4;
  const y = (db) => top + (1 - (Math.max(lo, Math.min(hi, db)) - lo) / (hi - lo)) * (bottom - top);
  ctx.font = "10px ui-sans-serif, sans-serif";
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (let db = hi; db >= lo; db -= 10) {
    ctx.fillStyle = C.line;
    ctx.fillRect(left, Math.round(y(db)), w - left, 1);
    ctx.fillStyle = C.muted;
    ctx.fillText(db, left - 4, y(db));
  }
  if (!spec) return;
  const bw = (w - left) / spec.length;
  ctx.textAlign = "center";
  spec.forEach(([fc, db], i) => {
    const x = left + i * bw;
    ctx.fillStyle = C.accent;
    ctx.fillRect(x + 1, y(db), Math.max(1, bw - 2), bottom - y(db));
    if ([31.5, 125, 500, 2000, 8000].includes(fc)) {
      ctx.fillStyle = C.muted;
      ctx.fillText(fc >= 1000 ? fc / 1000 + "k" : fc, x + bw / 2, bottom + 9);
    }
  });
}

let prevT = performance.now();
function render(t) {
  const dt = Math.min(0.2, (t - prevT) / 1000);
  prevT = t;
  drawBars(dt);
  drawLoudBar();
  drawHistory();
  drawScope();
  drawSpectrum();
  requestAnimationFrame(render);
}

// ---------- controls ----------
function fillPresets(list, id) {
  presetId = id;
  const sel = $("preset");
  sel.innerHTML = list.map((p) => `<option value="${p.id}">${p.name}</option>`).join("");
  sel.value = id;
}

const post = (url, body) =>
  fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });

$("preset").onchange = (e) => { presetId = e.target.value; post("/api/preset", { id: e.target.value }); };
$("btn-reset").onclick = () => { history = []; post("/api/reset"); };
$("btn-reset-warning").onclick = () => post("/api/reset-warning");
$("hist-range").onclick = (e) => {
  const s = e.target.dataset.s;
  if (!s) return;
  histRange = +s;
  for (const b of $("hist-range").children) b.classList.toggle("on", b === e.target);
};

const form = $("src-form");
function syncKind() {
  const kind = form.kind.value;
  for (const el of form.querySelectorAll("[class^=kind-]")) {
    el.hidden = !el.className.split(" ").includes("kind-" + kind);
  }
  $("ingest-url").textContent = (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ingest";
  if (kind === "device") loadDevices();
  if (kind === "push") loadNetinfo();
}

let netinfo = null;
async function loadNetinfo() {
  if (!netinfo) {
    try { netinfo = await (await fetch("/api/netinfo")).json(); } catch { netinfo = { addresses: [location.hostname], srt: false, rtmp: true }; }
  }
  updatePushHelp();
}

function pushKey() {
  const path = ($("f-key").value.trim().replace(/^\/+|\/+$/g, "")) || "meter";
  return path.includes("/") ? path : "live/" + path;
}

function updatePushHelp() {
  const proto = $("f-proto").value;
  const port = +$("f-port").value || (proto === "srt" ? 9000 : 1935);
  $("f-port").placeholder = proto === "srt" ? "9000" : "1935";
  const ip = netinfo?.addresses?.[0] || location.hostname;
  const path = pushKey();
  const cut = path.lastIndexOf("/");
  if (proto === "rtmp") {
    $("push-url").textContent = `rtmp://${ip}:${port}/${path.slice(0, cut)}`;
    $("push-key").textContent = path.slice(cut + 1);
  } else {
    $("push-url").textContent = `srt://${ip}:${port}`;
  }
  $("push-key-row").hidden = proto !== "rtmp";
  $("f-key").closest("label").hidden = proto !== "rtmp";
  const warn = [];
  if (netinfo && proto === "srt" && !netinfo.srt) warn.push("This machine's ffmpeg has no SRT support; use RTMP or install an ffmpeg build with libsrt.");
  if (netinfo?.addresses?.length > 1) warn.push("Other addresses on this machine: " + netinfo.addresses.slice(1).join(", "));
  $("push-warn").textContent = warn.join(" ");
}
for (const id of ["f-proto", "f-port", "f-key"]) $(id).addEventListener("input", updatePushHelp);
form.addEventListener("change", (e) => { if (e.target.name === "kind") syncKind(); });

async function loadDevices() {
  const sel = $("f-dev");
  sel.innerHTML = "<option>Loading…</option>";
  try {
    const res = await (await fetch("/api/devices")).json();
    if (!res.devices.length && last?.source?.config?.kind !== "device") {
      sel.innerHTML = `<option value="">${res.error || "No capture devices found"}</option>`;
      return;
    }
    sel.innerHTML = res.devices.map((d) => `<option value="${d.id}">${d.name}</option>`).join("");
    const cfg = last?.source?.config;
    if (cfg?.kind === "device") {
      if (!res.devices.some((d) => d.id === cfg.target)) {
        sel.insertAdjacentHTML("afterbegin", `<option value="${cfg.target}">"${cfg.target}" (any matching device, when connected)</option>`);
      }
      sel.value = cfg.target;
    }
  } catch (err) {
    sel.innerHTML = `<option value="">Could not list devices</option>`;
  }
}

$("btn-source").onclick = () => {
  const cfg = last?.source?.config;
  if (cfg) {
    form.kind.value = cfg.kind;
    if (cfg.kind === "url") $("f-url").value = cfg.target;
    if (cfg.kind === "ws") {
      $("f-ws").value = cfg.target;
      $("f-headers").value = Object.entries(cfg.headers || {}).map(([k, v]) => `${k}: ${v}`).join("\n");
      $("f-init").value = cfg.init_message || "";
    }
    if (cfg.kind === "ws" || cfg.kind === "ingest") {
      $("f-fmt").value = cfg.format || "s16le";
      if (cfg.sample_rate) $("f-rate").value = String(cfg.sample_rate);
      $("f-json").value = cfg.json_path || "auto";
    }
    if (cfg.kind === "socketio") {
      $("f-stt").value = cfg.target;
      $("f-stt-hq").checked = cfg.join_event === "join_audio_stream_hq";
    }
    if (cfg.kind === "push") {
      $("f-proto").value = cfg.protocol || "rtmp";
      $("f-port").value = cfg.port || "";
      $("f-key").value = cfg.target || "meter";
    }
    $("f-ch").value = String(cfg.channels || 0);
    $("f-rt").checked = !!cfg.realtime;
  }
  $("s-mode").value = last?.history_mode || "always";
  $("s-floor").value = String(specFloor);
  $("s-bar").value = String(BAR_MIN);
  $("s-hist").value = String(histFloor);
  $("dlg").returnValue = "";
  syncKind();
  $("dlg").showModal();
};

$("dlg").addEventListener("close", () => {
  if ($("dlg").returnValue !== "ok") return;
  const kind = form.kind.value;
  const target = {
    url: $("f-url").value.trim(), device: $("f-devname").value.trim() || $("f-dev").value, ws: $("f-ws").value.trim(), ingest: "ingest", push: pushKey(), socketio: $("f-stt").value.trim(),
  }[kind];
  if (!target) return;
  let channels = +$("f-ch").value;
  if (kind === "device" && !channels) channels = 2;
  const body = { kind, target, channels, realtime: kind === "url" ? ($("f-rt").checked || null) : null };
  if (kind === "ws" || kind === "ingest") {
    body.format = $("f-fmt").value;
    const raw = body.format !== "auto";
    body.sample_rate = raw ? +$("f-rate").value : 0;
    if (raw && !channels) body.channels = 1; // STT audio is almost always mono
    body.json_path = $("f-json").value.trim() || "auto";
  }
  if (kind === "socketio") {
    body.join_event = $("f-stt-hq").checked ? "join_audio_stream_hq" : "join_audio_stream";
  }
  if (kind === "push") {
    body.protocol = $("f-proto").value;
    body.port = +$("f-port").value || 0;
  }
  if (kind === "ws") {
    body.headers = {};
    for (const line of $("f-headers").value.split("\n")) {
      const i = line.indexOf(":");
      if (i > 0) body.headers[line.slice(0, i).trim()] = line.slice(i + 1).trim();
    }
    body.init_message = $("f-init").value;
  }
  history = [];
  post("/api/source", body).then(async (res) => {
    if (!res.ok) alert((await res.json()).error || "Could not start that source");
  });
});

$("dlg").addEventListener("close", () => {
  if (!["ok", "settings"].includes($("dlg").returnValue)) return;
  if (document.body.classList.contains("view-only")) return;
  post("/api/settings", {
    history_mode: $("s-mode").value,
    floors: { bar: +$("s-bar").value, hist: +$("s-hist").value, spec: +$("s-floor").value },
  }).then(async (res) => {
    if (!res.ok) alert((await res.json()).error);
  });
});

// Viewers on other machines get a read-only meter (the server enforces this too).
fetch("/api/whoami").then((r) => r.json()).then(({ can_control }) => {
  if (can_control) return;
  document.body.classList.add("view-only");
  $("preset").disabled = true;
}).catch(() => {});

connect();
requestAnimationFrame(render);
