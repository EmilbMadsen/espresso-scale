"use strict";
// Shots: the phone view of the espresso scale. Plain DOM, no libraries.
// Views by hash: "" list, "#shot-12" one shot, "#compare-3-7" curves on top of each other,
// "#maal" the targets every shot is judged against.

const PAGE = 30;
const MAX_COMPARE = 4;
const SVG = "http://www.w3.org/2000/svg";
const COLORS = ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)"];
const TARGETS_KEY = "shots.targets.v1";
const DEFAULT_TARGETS = { ratio: 2.0, tmin: 25, tmax: 32 };
// How far the ratio may drift from the target before a shot is "for meget"/"for lidt".
const RATIO_SLACK = 0.25;

const state = { shots: null, more: false, comparing: false, selected: new Set() };
const $ = (id) => document.getElementById(id);

// ------------------------------------------------------------------ helpers

function el(tag, attrs, ...kids) {
  const node = document.createElement(tag);
  return fill(node, attrs, kids);
}
function svg(tag, attrs, ...kids) {
  const node = document.createElementNS(SVG, tag);
  return fill(node, attrs, kids);
}
function fill(node, attrs, kids) {
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value == null || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "text") node.textContent = value;
    // CSSOM, not the style attribute: the page's CSP blocks inline style attributes.
    else if (key === "style") for (const [prop, v] of Object.entries(value)) node.style.setProperty(prop, v);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    node.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return node;
}

const numberFormats = new Map();
function num(value, digits = 1) {
  if (value == null || Number.isNaN(value)) return "–";
  if (!numberFormats.has(digits)) {
    numberFormats.set(digits, new Intl.NumberFormat("da-DK", {
      minimumFractionDigits: digits, maximumFractionDigits: digits,
    }));
  }
  return numberFormats.get(digits).format(value);
}
const unit = (value, u, digits = 1) => (value == null ? "–" : `${num(value, digits)} ${u}`);
const ratio = (shot) => (shot.ratio == null ? null : `1:${num(shot.ratio, 1)}`);
const parseNum = (text) => {
  const raw = String(text).trim().replace(",", ".");
  return raw === "" ? null : Number(raw);
};

const clockFormat = new Intl.DateTimeFormat("da-DK", { hour: "2-digit", minute: "2-digit" });
const dayFormat = new Intl.DateTimeFormat("da-DK", { weekday: "long", day: "numeric", month: "short" });
const shortDayFormat = new Intl.DateTimeFormat("da-DK", { weekday: "short", day: "numeric", month: "short" });
const clock = (iso) => clockFormat.format(new Date(iso));
function dayKey(iso) {
  const d = new Date(iso);
  return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
}
function dayLabel(iso) {
  const d = new Date(iso);
  const today = new Date();
  const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
  if (dayKey(iso) === dayKey(today.toISOString())) return "I dag";
  if (dayKey(iso) === dayKey(yesterday.toISOString())) return "I går";
  const label = dayFormat.format(d);
  return label.charAt(0).toUpperCase() + label.slice(1);
}
const shotTitle = (shot) => `${shortDayFormat.format(new Date(shot.started_at))} · ${clock(shot.started_at)}`;
function greeting() {
  const h = new Date().getHours();
  if (h < 5) return "God nat";
  if (h < 10) return "God morgen";
  if (h < 12) return "God formiddag";
  if (h < 18) return "God eftermiddag";
  return "God aften";
}

function median(values) {
  const v = values.filter((x) => x != null).sort((a, b) => a - b);
  if (!v.length) return null;
  const mid = Math.floor(v.length / 2);
  return v.length % 2 ? v[mid] : (v[mid - 1] + v[mid]) / 2;
}

async function api(path, options = {}) {
  const res = await fetch(`api/${path}`, {
    credentials: "same-origin",
    ...options,
    headers: { Accept: "application/json", ...(options.headers || {}) },
  });
  if (res.status === 401 || res.status === 403) {
    throw new Error("Du er ikke logget ind længere. Genindlæs siden for at logge ind igen.");
  }
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error || `Serveren svarede ${res.status}.`);
  return body;
}

// A short tap of the vibration motor, only after a real touch (browsers refuse it otherwise).
function buzz() {
  if (navigator.vibrate && (!navigator.userActivation || navigator.userActivation.hasBeenActive)) {
    navigator.vibrate(12);
  }
}

function setBar(title, { back = false, compare = false } = {}) {
  $("title").textContent = title;
  $("back").hidden = !back;
  $("compare-toggle").hidden = !compare;
  document.title = title === "Shots" ? "Shots" : `${title} · Shots`;
}

function render(...nodes) {
  const view = $("view");
  view.classList.remove("view-in");
  view.replaceChildren(...nodes);
  void view.offsetWidth; // restart the entrance animation
  view.classList.add("view-in");
}

function showError(err) {
  render(el("p", { class: "error", text: err.message || String(err) }));
}

// ------------------------------------------------------------------ targets

// Targets live on this device only: they are a preference, not shot data.
function targets() {
  try {
    const saved = JSON.parse(localStorage.getItem(TARGETS_KEY) || "null");
    if (saved && saved.ratio > 0 && saved.tmin > 0 && saved.tmax > saved.tmin) return saved;
  } catch { /* fall through to the defaults */ }
  return { ...DEFAULT_TARGETS };
}
function saveTargets(t) {
  localStorage.setItem(TARGETS_KEY, JSON.stringify(t));
}
const targetText = (t) => `1:${num(t.ratio, 1)} · ${num(t.tmin, 0)}–${num(t.tmax, 0)} s`;

/** How a shot did against the targets: { cls: "ok" | "warn", text } or null when unknown. */
function verdict(shot, t = targets()) {
  const s = shot.flow_duration_s;
  if (s == null) return null;
  if (s < t.tmin) return { cls: "warn", text: "For hurtig" };
  if (s > t.tmax) return { cls: "warn", text: "For langsom" };
  if (shot.ratio != null) {
    if (shot.ratio > t.ratio + RATIO_SLACK) return { cls: "warn", text: "For meget i koppen" };
    if (shot.ratio < t.ratio - RATIO_SLACK) return { cls: "warn", text: "For lidt i koppen" };
  }
  return { cls: "ok", text: "I mål" };
}
function verdictNode(shot, chip = false) {
  const v = verdict(shot);
  return v ? el("span", { class: `verdict ${v.cls}${chip ? " chip" : ""}`, text: v.text }) : null;
}

// ------------------------------------------------------------------ chart

function niceStep(max, ticks) {
  const raw = max / ticks;
  const power = 10 ** Math.floor(Math.log10(raw));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * power >= raw) return m * power;
  return 10 * power;
}

/**
 * series: [{ t: [s], w: [g], f: [g/s] | null, color, label }]
 * markers: [{ x, label, cls }]
 * band: { from, to } seconds shaded as the target window; targetYield: dashed line in grams.
 */
function chart({ series, markers = [], flow = true, height = 230, band = null, targetYield = null, animate = false }) {
  const W = 360, H = height, L = 34, R = flow ? 34 : 12, T = 26, B = 24;
  const single = series.length === 1;
  // Show at most 4 s of pre-roll, but always room for the pump-start marker.
  const dataStart = Math.max(-4, Math.min(...series.map((s) => s.t[0])));
  const xmin = Math.min(dataStart, ...markers.map((m) => m.x - 1));
  const xmax = Math.max(...series.map((s) => s.t[s.t.length - 1]), band ? band.to + 2 : -Infinity);
  const pts = series.map((s) => s.t.map((t, i) => i).filter((i) => s.t[i] >= xmin));
  const wTop = Math.max(5, targetYield || 0, ...series.flatMap((s, k) => pts[k].map((i) => s.w[i])));
  const fTop = flow ? Math.max(1, ...series.flatMap((s, k) => (s.f ? pts[k].map((i) => s.f[i]) : []))) : 1;
  const wStep = niceStep(wTop * 1.08, 4), wMax = Math.ceil((wTop * 1.08) / wStep) * wStep;
  const fStep = niceStep(fTop * 1.1, 4), fMax = Math.ceil((fTop * 1.1) / fStep) * fStep;
  const xStep = xmax - xmin > 40 ? 10 : 5;
  const X = (t) => L + ((t - xmin) / (xmax - xmin || 1)) * (W - L - R);
  const Yw = (w) => H - B - (Math.max(0, w) / wMax) * (H - T - B);
  const Yf = (f) => H - B - (Math.max(0, f) / fMax) * (H - T - B);

  const root = svg("svg", {
    class: `chart${animate ? " animate" : ""}`, viewBox: `0 0 ${W} ${H}`, role: "img",
    "aria-label": series.map((s) => s.label).filter(Boolean).join(", ") || "Vægt og flow over tid",
  });
  if (band) {
    const x1 = X(Math.max(xmin, band.from)), x2 = X(Math.min(xmax, band.to));
    root.append(svg("rect", { class: "band", x: x1, y: T, width: Math.max(0, x2 - x1), height: H - T - B, rx: 4 }));
  }
  for (let w = 0; w <= wMax + 1e-9; w += wStep) {
    root.append(svg("line", { class: "grid", x1: L, x2: W - R, y1: Yw(w), y2: Yw(w) }));
    root.append(svg("text", { x: L - 6, y: Yw(w) + 4, "text-anchor": "end", text: num(w, 0) }));
  }
  if (flow) {
    for (let f = 0; f <= fMax + 1e-9; f += fStep) {
      root.append(svg("text", { x: W - R + 6, y: Yf(f) + 4, text: num(f, fStep < 1 ? 1 : 0) }));
    }
  }
  for (let t = Math.ceil(xmin / xStep) * xStep; t <= xmax; t += xStep) {
    root.append(svg("text", { x: X(t), y: H - 6, "text-anchor": "middle", text: `${t}` }));
  }
  // Units sit above the plot, clear of the top tick labels.
  root.append(svg("text", { x: L - 6, y: 11, "text-anchor": "end", text: "g" }));
  if (flow) root.append(svg("text", { x: W - R + 6, y: 11, text: "g/s" }));
  if (targetYield) {
    root.append(svg("line", { class: "target", x1: L, x2: W - R, y1: Yw(targetYield), y2: Yw(targetYield) }));
    root.append(svg("text", {
      // Just under the line, mid-chart: clear of the marker labels above and of the weight curve,
      // which is still well below the target there.
      class: "band-label mark-label", x: L + (W - L - R) * 0.5, y: Yw(targetYield) + 13, "text-anchor": "middle",
      text: `mål ${num(targetYield, 0)} g`,
    }));
  }

  for (const m of markers) {
    if (m.x < xmin || m.x > xmax) continue;
    root.append(svg("line", { class: `mark ${m.cls || ""}`, x1: X(m.x), x2: X(m.x), y1: T, y2: H - B }));
    root.append(svg("text", {
      class: `mark-label ${m.cls || ""}`, x: X(m.x) + 4, y: T + 10 + (m.row || 0) * 12, text: m.label,
    }));
  }
  series.forEach((s, k) => {
    const line = (ys, scale) => pts[k].map((i, n) => `${n ? "L" : "M"}${X(s.t[i]).toFixed(1)} ${scale(ys[i]).toFixed(1)}`).join("");
    const draw = animate ? { pathLength: 1 } : {};
    if (flow && s.f) {
      if (single) {
        const first = pts[k][0], last = pts[k][pts[k].length - 1];
        const area = `${line(s.f, Yf)}L${X(s.t[last]).toFixed(1)} ${Yf(0)}L${X(s.t[first]).toFixed(1)} ${Yf(0)}Z`;
        root.append(svg("path", { class: "f-area", d: area }));
      }
      root.append(svg("path", { class: "f", d: line(s.f, Yf), ...draw, style: single ? null : { stroke: s.color, opacity: ".45", "stroke-dasharray": "3 3" } }));
    }
    root.append(svg("path", { class: "w", d: line(s.w, Yw), ...draw, style: s.color ? { stroke: s.color } : null }));
    if (single) {
      const last = pts[k][pts[k].length - 1];
      root.append(svg("circle", { class: "end-dot", cx: X(s.t[last]), cy: Yw(s.w[last]), r: 4 }));
    }
  });

  // Touch or hover: a cursor with the values at that moment.
  const cursor = svg("line", { class: "cursor", y1: T, y2: H - B, visibility: "hidden" });
  root.append(cursor);
  const readout = el("div", { class: "readout num", hidden: true });
  const at = (s, t) => {
    let best = 0;
    for (let i = 1; i < s.t.length; i++) if (Math.abs(s.t[i] - t) < Math.abs(s.t[best] - t)) best = i;
    return best;
  };
  const move = (event) => {
    const box = root.getBoundingClientRect();
    const x = ((event.clientX - box.left) / box.width) * W;
    const t = Math.min(xmax, Math.max(xmin, xmin + ((x - L) / (W - L - R)) * (xmax - xmin)));
    cursor.setAttribute("x1", X(t));
    cursor.setAttribute("x2", X(t));
    cursor.setAttribute("visibility", "visible");
    const parts = series.map((s) => {
      const i = at(s, t);
      return single && s.f ? `${num(s.w[i])} g · ${num(s.f[i])} g/s` : `${num(s.w[i])} g`;
    });
    readout.textContent = `${num(t)} s · ${parts.join(" / ")}`;
    readout.hidden = false;
  };
  const leave = () => { cursor.setAttribute("visibility", "hidden"); readout.hidden = true; };
  root.addEventListener("pointerdown", move);
  root.addEventListener("pointermove", move);
  root.addEventListener("pointerleave", leave);
  root.addEventListener("pointercancel", leave);

  return el("div", { class: "chart-box" }, readout, root);
}

/** The list's little curve: weight from first drops, on a shared time scale so speed shows. */
function spark(thumb, v) {
  const t = targets();
  const idx = thumb.t_s.map((x, i) => i).filter((i) => thumb.t_s[i] >= -1);
  const t0 = -1;
  const t1 = Math.max(thumb.t_s[idx[idx.length - 1]], t.tmax + 6);
  const top = Math.max(5, ...idx.map((i) => thumb.weight_g[i]));
  const X = (s) => 1 + ((s - t0) / (t1 - t0)) * 62;
  const d = idx.map((i, n) => {
    const y = 32 - (Math.max(0, thumb.weight_g[i]) / top) * 28;
    return `${n ? "L" : "M"}${X(thumb.t_s[i]).toFixed(1)} ${y.toFixed(1)}`;
  }).join("");
  const stroke = v && v.cls === "warn" ? "var(--muted)" : "var(--flow)";
  return svg("svg", { class: "spark", viewBox: "0 0 64 34", "aria-hidden": "true" },
    svg("path", { d, fill: "none", stroke, "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round" }));
}

// ------------------------------------------------------------------ list

async function loadShots(more = false) {
  const before = more && state.shots.length ? `&before_id=${state.shots[state.shots.length - 1].id}` : "";
  const { shots } = await api(`shots?limit=${PAGE}${before}`);
  state.shots = more ? state.shots.concat(shots) : shots;
  state.more = shots.length === PAGE;
}

async function showList() {
  setBar("Shots", { compare: true });
  if (!state.shots) {
    render(el("p", { class: "empty", text: "Henter shots…" }));
    await loadShots();
  }
  renderList();
}

function weekLine(shots) {
  const weekAgo = Date.now() - 7 * 864e5;
  const week = shots.filter((s) => new Date(s.started_at).getTime() >= weekAgo);
  if (!week.length) return el("p", { text: "Ingen shots de seneste 7 dage." });
  const ok = week.filter((s) => (verdict(s) || {}).cls === "ok").length;
  return el("p", { class: "num" },
    el("b", { text: `${week.length} shots` }), " denne uge · ",
    el("b", { text: `${ok} i mål` }), " · median ",
    el("b", { text: unit(median(week.map((s) => s.flow_duration_s)), "s", 0) }));
}

function renderList() {
  const shots = state.shots;
  const head = el("div", { class: "greeting" },
    el("h2", { text: greeting() }),
    shots.length ? weekLine(shots) : null,
    el("p", {}, el("a", { href: "#maal", class: "back", text: `Mål: ${targetText(targets())} ›` })));
  if (!shots.length) {
    render(head, el("div", { class: "empty" },
      el("p", { text: "Ingen shots endnu." }),
      el("p", { text: "Når broen har uploadet det første shot fra vægten, dukker det op her." })));
    return;
  }
  const nodes = [head];
  let day = null;
  let group = null;
  for (const shot of shots) {
    if (dayKey(shot.started_at) !== day) {
      day = dayKey(shot.started_at);
      nodes.push(el("h2", { class: "day", text: dayLabel(shot.started_at) }));
      group = el("div", { class: "list" });
      nodes.push(group);
    }
    group.append(card(shot));
  }
  if (state.more) {
    nodes.push(el("button", {
      class: "secondary more", type: "button", text: "Vis ældre shots",
      onclick: async (event) => {
        event.target.disabled = true;
        try { await loadShots(true); renderList(); } catch (err) { showError(err); }
      },
    }));
  }
  render(...nodes);
}

function card(shot) {
  const v = verdict(shot);
  const selected = state.selected.has(shot.id);
  // The verdict shows only as the curve's colour here; the line below tells something about the
  // shot instead: the first line of its notes, or else its ratio.
  const note = (shot.notes || "").split("\n")[0].trim();
  const sub = note || ratio(shot);
  return el("a", {
    class: `card${selected ? " selected" : ""}`, href: `#shot-${shot.id}`,
    "aria-pressed": state.comparing ? String(selected) : null,
    "aria-label": v ? `${clock(shot.started_at)}, ${unit(shot.yield_g, "g")}, ${v.text}` : null,
    onclick: (event) => {
      if (!state.comparing) return;
      event.preventDefault();
      toggleSelected(shot.id);
      event.currentTarget.classList.toggle("selected", state.selected.has(shot.id));
      event.currentTarget.setAttribute("aria-pressed", String(state.selected.has(shot.id)));
    },
  },
  spark(shot.thumb, v),
  el("div", { class: "mid" },
    el("span", { class: "when num", text: `${clock(shot.started_at)} · ${shot.bean || "Ingen bønne"}` }),
    sub ? el("span", { class: `sub${note ? " note" : " num"}`, text: sub }) : null),
  el("div", { class: "right num" },
    el("span", { class: "yield" }, num(shot.yield_g), el("small", { text: "g" })),
    el("span", { class: "time", text: unit(shot.flow_duration_s, "s", 0) })));
}

function toggleSelected(id) {
  if (state.selected.has(id)) state.selected.delete(id);
  else if (state.selected.size < MAX_COMPARE) state.selected.add(id);
  updateTray();
}

function setComparing(on) {
  state.comparing = on;
  if (!on) state.selected.clear();
  $("compare-toggle").setAttribute("aria-pressed", String(on));
  $("compare-toggle").textContent = on ? "Færdig" : "Sammenlign";
  document.body.classList.toggle("comparing", on);
  updateTray();
  if (!location.hash && state.shots) renderList();
}

function updateTray() {
  const n = state.selected.size;
  $("tray").hidden = !state.comparing || !!location.hash;
  $("tray-text").textContent = n < 2 ? `Vælg 2–${MAX_COMPARE} shots` : `${n} shots valgt`;
  const go = $("tray-go");
  go.setAttribute("aria-disabled", String(n < 2));
  go.href = `#compare-${[...state.selected].join("-")}`;
}

// ------------------------------------------------------------------ one shot

function markersFor(shot) {
  const marks = [{ x: 0, label: "første dråbe" }];
  const pump = shot.machine && shot.machine.pump_to_first_drops_s;
  if (pump != null) marks.push({ x: -pump, label: "pumpe", cls: "pump", row: 1 });
  return marks;
}

function stat(label, value, note) {
  return el("div", { class: "stat" }, el("span", { text: label }), el("b", { class: "num", text: value }),
    note ? el("small", { text: note }) : null);
}

function hero(shot) {
  const t = targets();
  const from = shot.dose_g
    ? el("span", { class: "from num" }, "fra ", el("b", { text: unit(shot.dose_g, "g") }), " · ", el("b", { text: ratio(shot) }))
    : el("span", { class: "from" }, "Tilføj dosis for at se ratio");
  return el("section", { class: "hero" },
    el("div", { class: "big" },
      el("span", { class: "yield num" }, num(shot.yield_g), el("small", { text: "g" })),
      el("div", { class: "side" }, from, verdictNode(shot, true))),
    el("div", { class: "meta num" },
      shot.bean ? el("b", { text: shot.bean }) : "Ingen bønne",
      ` · ${unit(shot.flow_duration_s, "s")} · mål ${targetText(t)}`));
}

async function showShot(id) {
  setBar("Shot", { back: true });
  render(el("p", { class: "empty", text: "Henter shot…" }));
  const shot = await api(`shots/${id}`);
  setBar(shotTitle(shot), { back: true });
  const t = targets();
  const c = shot.curve;
  const m = shot.machine;
  render(
    hero(shot),
    chart({
      series: [{ t: c.t_s, w: c.weight_g, f: c.flow_gps }],
      markers: markersFor(shot),
      band: { from: t.tmin, to: t.tmax },
      targetYield: shot.dose_g ? shot.dose_g * t.ratio : null,
      animate: true,
    }),
    el("div", { class: "legend" },
      el("span", {}, el("i", { style: { background: "var(--weight)" } }), "vægt"),
      el("span", {}, el("i", { class: "area", style: { background: "var(--flow)" } }), "flow"),
      el("span", {}, el("i", { class: "band" }), "målvindue"),
      el("span", { text: "sekunder fra første dråbe" })),
    el("div", { class: "stats" },
      stat("Hovedflow", unit(shot.main_flow_gps, "g/s"), "10–90 % af udbyttet"),
      stat("Topflow", unit(shot.peak_flow_gps, "g/s")),
      stat("Gns. flow", unit(shot.mean_flow_gps, "g/s")),
      m && m.pump_to_first_drops_s != null ? stat("Pumpe → dråbe", unit(m.pump_to_first_drops_s, "s")) : null,
      m ? stat("Pumpetid", unit(m.extraction_seconds, "s"), "målt af maskinen") : null,
      m && m.target_temperature != null ? stat("Temperatur", unit(m.target_temperature, "°C", 0)) : null),
    machineLine(shot),
    el("h2", { class: "section-title", text: "Noter" }),
    notesForm(shot),
  );
}

function machineLine(shot) {
  if (shot.machine) {
    return el("p", { class: "machine" }, el("span", { class: "pill", text: "Parret" }),
      `med maskinens shot kl. ${clock(shot.machine.time)}`,
      shot.ended_by_cup_lifted ? " · koppen blev løftet før flowet stoppede" : "");
  }
  const status = el("span", { class: "status" });
  return el("p", { class: "machine" }, el("span", { class: "pill off", text: "Ikke parret" }),
    "Maskinens shot er ikke fundet endnu.",
    el("button", {
      class: "secondary", type: "button", text: "Søg nu",
      onclick: async (event) => {
        event.target.disabled = true;
        status.textContent = "Søger…";
        try {
          const { matched } = await api("match", { method: "POST" });
          if (matched) { state.shots = null; await showShot(shot.id); return; }
          status.textContent = "Intet match i maskinens seneste 15 shots.";
        } catch (err) {
          status.textContent = err.message;
        }
        event.target.disabled = false;
      },
    }), status);
}

function notesForm(shot) {
  const beans = [...new Set((state.shots || []).map((s) => s.bean).filter(Boolean))];
  const status = el("span", { class: "status", role: "status" });
  const dose = el("input", {
    id: "dose", name: "dose", inputmode: "decimal", autocomplete: "off", placeholder: "18,0",
    value: shot.dose_g == null ? "" : num(shot.dose_g),
  });
  const bean = el("input", { id: "bean", name: "bean", list: "beans", autocomplete: "off", maxlength: 200, placeholder: "Kenya Kiambu", value: shot.bean || "" });
  const notes = el("textarea", { id: "notes", name: "notes", maxlength: 2000, placeholder: "Smag, kværnning, hvad du vil prøve næste gang" });
  notes.value = shot.notes || "";
  const save = el("button", { class: "primary", type: "submit", text: "Gem" });
  return el("form", {
    class: "notes",
    onsubmit: async (event) => {
      event.preventDefault();
      const doseValue = parseNum(dose.value);
      if (doseValue != null && !(doseValue > 0 && doseValue < 100)) {
        status.textContent = "Dosis skal være et tal mellem 0 og 100 g.";
        dose.focus();
        return;
      }
      save.disabled = true;
      status.textContent = "Gemmer…";
      try {
        const updated = await api(`shots/${shot.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ dose_g: doseValue, bean: bean.value, notes: notes.value }),
        });
        if (state.shots) {
          const i = state.shots.findIndex((s) => s.id === shot.id);
          if (i >= 0) state.shots[i] = { ...updated, thumb: state.shots[i].thumb };
        }
        buzz();
        // Dose changes the ratio, the verdict and the target line: redraw the shot.
        await showShot(shot.id);
        return;
      } catch (err) {
        status.textContent = err.message;
      }
      save.disabled = false;
    },
  },
  el("div", { class: "row" },
    el("label", { for: "dose" }, "Dosis (g)", dose),
    el("label", { for: "bean" }, "Bønne", bean)),
  el("datalist", { id: "beans" }, beans.map((b) => el("option", { value: b }))),
  el("label", { for: "notes" }, "Noter", notes),
  el("div", { class: "actions" }, save, status));
}

// ------------------------------------------------------------------ targets view

function showTargets() {
  setBar("Mål", { back: true });
  const t = targets();
  const status = el("span", { class: "status", role: "status" });
  const field = (id, label, value, digits) => el("label", { for: id }, label,
    el("input", { id, name: id, inputmode: "decimal", autocomplete: "off", value: num(value, digits) }));
  render(
    el("section", { class: "greeting" },
      el("h2", { text: "Dine mål" }),
      el("p", { text: "Hvert shot bliver vurderet mod dem. De gemmes kun på denne telefon." })),
    el("form", {
      class: "notes",
      onsubmit: (event) => {
        event.preventDefault();
        const next = {
          ratio: parseNum($("ratio").value), tmin: parseNum($("tmin").value), tmax: parseNum($("tmax").value),
        };
        if (!(next.ratio >= 1 && next.ratio <= 5)) { status.textContent = "Ratio skal være mellem 1 og 5."; return; }
        if (!(next.tmin > 0 && next.tmax > next.tmin && next.tmax < 120)) {
          status.textContent = "Tiden skal være fra–til i sekunder, fx 25 og 32.";
          return;
        }
        saveTargets(next);
        buzz();
        location.hash = "";
      },
    },
    el("div", { class: "row three" },
      field("ratio", "Ratio 1:", t.ratio, 1),
      field("tmin", "Fra (s)", t.tmin, 0),
      field("tmax", "Til (s)", t.tmax, 0)),
    el("p", { class: "hint", text: "Tiden måles fra første dråbe til flowet stopper. Et shot er i mål, når tiden er i vinduet og ratioen højst 0,25 fra målet." }),
    el("div", { class: "actions" }, el("button", { class: "primary", type: "submit", text: "Gem mål" }), status)),
  );
}

// ------------------------------------------------------------------ compare

async function showCompare(ids) {
  setBar("Sammenligning", { back: true });
  render(el("p", { class: "empty", text: "Henter shots…" }));
  const shots = await Promise.all(ids.map((id) => api(`shots/${id}`)));
  const t = targets();
  const series = shots.map((s, k) => ({
    t: s.curve.t_s, w: s.curve.weight_g, f: s.curve.flow_gps, color: COLORS[k], label: shotTitle(s),
  }));
  const row = (label, fn, cls) => el("tr", { class: cls }, el("th", { scope: "row", text: label }),
    shots.map((s) => el("td", { class: "num", text: fn(s) })));
  const table = el("table", { class: "compare-table" },
    el("thead", {}, el("tr", {}, el("th", {}),
      shots.map((s, k) => el("th", { scope: "col" }, el("i", { style: { background: COLORS[k] } }), clock(s.started_at))))),
    el("tbody", {},
      row("Udbytte", (s) => unit(s.yield_g, "g")),
      row("Flowtid", (s) => unit(s.flow_duration_s, "s")),
      row("Ratio", (s) => ratio(s) || "–"),
      row("Vurdering", (s) => (verdict(s) || { text: "–" }).text, "wrap"),
      row("Hovedflow", (s) => unit(s.main_flow_gps, "g/s")),
      row("Pumpe → dråbe", (s) => unit(s.machine && s.machine.pump_to_first_drops_s, "s")),
      row("Bønne", (s) => s.bean || "–", "wrap")));
  render(
    chart({ series, flow: true, band: { from: t.tmin, to: t.tmax } }),
    el("div", { class: "legend" },
      shots.map((s, k) => el("a", { href: `#shot-${s.id}` }, el("i", { style: { background: COLORS[k] } }), shotTitle(s))),
      el("span", { text: "fuld linje: vægt · stiplet: flow" })),
    el("div", { class: "table-wrap" }, table));
}

// ------------------------------------------------------------------ routing

async function route() {
  const hash = location.hash.slice(1);
  updateTray();
  window.scrollTo(0, 0);
  try {
    let match;
    if ((match = /^shot-(\d+)$/.exec(hash))) await showShot(Number(match[1]));
    else if ((match = /^compare-(\d+(?:-\d+){1,3})$/.exec(hash))) await showCompare(match[1].split("-").map(Number));
    else if (hash === "maal") showTargets();
    else await showList();
  } catch (err) {
    showError(err);
  }
}

document.addEventListener("DOMContentLoaded", () => {
  $("compare-toggle").addEventListener("click", () => setComparing(!state.comparing));
  $("back").addEventListener("click", (event) => {
    event.preventDefault();
    location.hash = "";
  });
  window.addEventListener("hashchange", route);
  route();
});
