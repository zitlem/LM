"use strict";
// The History graph, shared by the main, compact and history pages.
// rows: [epochSeconds, momentary, shortTerm, truePeak]
function drawGraph(canvas, rows, t0, t1, { preset: p, floor, pointer }) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const left = 34, right = w - 4, top = 6, bottom = h - 18, span = Math.max(1, t1 - t0);
  const lo = floor || p.target - 24, hi = p.target + 12;
  const x = (t) => left + ((t - t0) / span) * (right - left);
  const y = (l) => top + (1 - (Math.max(lo, Math.min(hi, l)) - lo) / (hi - lo)) * (bottom - top);
  const fmt = (v) => (v === null || v === undefined ? "–" : v.toFixed(1));

  ctx.font = "10px ui-sans-serif, sans-serif";
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (let l = Math.ceil(lo / 6) * 6; l <= hi; l += 6) {
    ctx.fillStyle = "#262b33";
    ctx.fillRect(left, Math.round(y(l)), right - left, 1);
    ctx.fillStyle = "#8a93a1";
    ctx.fillText(l, left - 4, y(l));
  }
  ctx.fillStyle = "rgba(62,207,110,.12)";
  ctx.fillRect(left, y(p.target + p.tolerance), right - left, y(p.target - p.tolerance) - y(p.target + p.tolerance));
  ctx.fillStyle = "#3ecf6e";
  ctx.fillRect(left, Math.round(y(p.target)), right - left, 1);

  // time labels (fewer on narrow screens so they don't collide)
  ctx.fillStyle = "#8a93a1";
  const n = w < 480 ? 2 : 4;
  for (let i = 0; i <= n; i++) {
    ctx.textAlign = i === 0 ? "left" : i === n ? "right" : "center";
    const t = t0 + (span * i) / n;
    ctx.fillText(new Date(t * 1000).toTimeString().slice(0, span >= 3600 ? 5 : 8), x(t), bottom + 10);
  }

  const seen = rows.filter((r) => r[0] >= t0 && r[0] <= t1);
  // bucket to at most one point per pixel column
  const step = Math.max(1, Math.ceil(seen.length / (right - left)));
  const pts = [];
  for (let i = 0; i < seen.length; i += step) {
    const best = [seen[i][0], null, null, null];
    for (const r of seen.slice(i, i + step))
      for (let k = 1; k < 4; k++)
        if (r[k] !== null && r[k] !== undefined) best[k] = best[k] === null ? r[k] : Math.max(best[k], r[k]);
    pts.push(best);
  }

  // momentary as a filled area, short-term as a line
  ctx.fillStyle = "rgba(197,210,228,.18)";
  for (const [t, m] of pts)
    if (m !== null) ctx.fillRect(x(t), y(m), Math.max(1, (right - left) / span * step), bottom - y(m));
  ctx.lineWidth = 1.5;
  ctx.strokeStyle = "#c5d2e4";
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
  ctx.fillStyle = "#ff5a4f";
  for (const [t, , , tp] of pts) if (tp !== null && tp > p.max_tp) ctx.fillRect(x(t), top, 2, 6);

  if (pointer === null || pointer < left || pointer > right) return;
  let near = null;
  for (const pt of pts) if (!near || Math.abs(x(pt[0]) - pointer) < Math.abs(x(near[0]) - pointer)) near = pt;
  if (!near || Math.abs(x(near[0]) - pointer) > 12) return;
  const [t, m, s, tp] = near;
  const lines = [`${new Date(t * 1000).toTimeString().slice(0, 8)}   S ${fmt(s)}   M ${fmt(m)} LUFS`];
  if (tp !== null) lines[0] += `   TP ${fmt(tp)} dBTP`;
  if (ctx.measureText(lines[0]).width + 12 > right - left) lines.splice(0, 1, ...lines[0].split(/   (?=M )/));
  ctx.fillStyle = "#8a93a1";
  ctx.fillRect(Math.round(x(t)), top, 1, bottom - top);
  const tw = Math.max(...lines.map((l) => ctx.measureText(l).width)) + 12;
  const bx = Math.max(left, Math.min(right - tw, x(t) - tw / 2));
  ctx.fillStyle = "rgba(11,13,16,.92)";
  ctx.fillRect(bx, top, tw, 6 + 14 * lines.length);
  ctx.fillStyle = "#e6e9ee";
  ctx.textAlign = "left";
  lines.forEach((l, i) => ctx.fillText(l, bx + 6, top + 10 + 14 * i));
}
