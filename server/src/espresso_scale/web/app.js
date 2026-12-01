"use strict";
// Shots: the phone view of the espresso scale. Plain DOM, no libraries.
// Views by hash: "" list, "#shot-12" one shot, "#compare-3-7" curves on top of each other.

const PAGE = 30;
const MAX_COMPARE = 4;
const SVG = "http://www.w3.org/2000/svg";
const COLORS = ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)"];
// The list's curves share one time axis this long (or longer), so a fast shot looks fast.
const SPARK_SECONDS = 38;
// The list fetches new shots this often while it is on screen, and whenever the app comes back.
const REFRESH_MS = 30_000;

const state = { shots: null, more: false, comparing: false, selected: new Set(), back: "" };
const GHOST_KEY = "shots.ghost.v1"; // "off" hides the best shot's curve behind a shot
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

// replaceChildren would write a left-out (null) part as the text "null".
const present = (nodes) => nodes.flat().filter((n) => n != null && n !== false);

function render(...nodes) {
  const view = $("view");
  view.classList.remove("view-in");
  view.replaceChildren(...present(nodes));
  void view.offsetWidth; // restart the entrance animation
  view.classList.add("view-in");
}

// Swap in new content without the entrance animation (a background refresh).
function rerender(...nodes) {
  $("view").replaceChildren(...present(nodes));
}

// Shot time: the machine's pump time once matched, else the scale's flow time (marked as such).
const machineSeconds = (shot) => (shot.machine ? shot.machine.extraction_seconds : null);
function shotTime(shot, digits = 0) {
  const machine = machineSeconds(shot);
  if (machine != null) return { text: unit(machine, "s", digits), fromScale: false };
  return { text: `${unit(shot.flow_duration_s, "s", digits)} vægt`, fromScale: true };
}

function showError(err) {
  render(el("p", { class: "error", text: err.message || String(err) }));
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
 */
function chart({ series, markers = [], flow = true, height = 230, animate = false }) {
  const W = 360, H = height, L = 34, R = flow ? 34 : 12, T = 26, B = 24;
  // A ghost series (the best shot of the coffee) is drawn behind, as weight only.
  const single = series.filter((s) => !s.ghost).length === 1;
  // Show at most 4 s of pre-roll, but always room for the pump-start marker.
  const dataStart = Math.max(-4, Math.min(...series.map((s) => s.t[0])));
  const xmin = Math.min(dataStart, ...markers.map((m) => m.x - 1));
  const xmax = Math.max(...series.map((s) => s.t[s.t.length - 1]));
  const pts = series.map((s) => s.t.map((t, i) => i).filter((i) => s.t[i] >= xmin));
  const wTop = Math.max(5, ...series.flatMap((s, k) => pts[k].map((i) => s.w[i])));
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

  for (const m of markers) {
    if (m.x < xmin || m.x > xmax) continue;
    root.append(svg("line", { class: `mark ${m.cls || ""}`, x1: X(m.x), x2: X(m.x), y1: T, y2: H - B }));
    const end = m.anchor === "end";
    root.append(svg("text", {
      class: `mark-label ${m.cls || ""}`, x: X(m.x) + (end ? -4 : 4), y: T + 10 + (m.row || 0) * 12,
      "text-anchor": end ? "end" : null, text: m.label,
    }));
  }
  series.forEach((s, k) => {
    if (!s.ghost) return;
    const d = pts[k].map((i, n) => `${n ? "L" : "M"}${X(s.t[i]).toFixed(1)} ${Yw(s.w[i]).toFixed(1)}`).join("");
    root.append(svg("path", { class: "ghost", d }));
  });
  series.forEach((s, k) => {
    if (s.ghost) return;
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
    const showGhost = !root.closest(".hide-ghost");
    const parts = series.filter((s) => !s.ghost || showGhost).map((s) => {
      const i = at(s, t);
      if (s.ghost) return `bedste ${num(s.w[i])} g`;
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
function spark(thumb) {
  const idx = thumb.t_s.map((x, i) => i).filter((i) => thumb.t_s[i] >= -1);
  const t0 = -1;
  const t1 = Math.max(thumb.t_s[idx[idx.length - 1]], SPARK_SECONDS);
  const top = Math.max(5, ...idx.map((i) => thumb.weight_g[i]));
  const X = (s) => 1 + ((s - t0) / (t1 - t0)) * 62;
  const d = idx.map((i, n) => {
    const y = 32 - (Math.max(0, thumb.weight_g[i]) / top) * 28;
    return `${n ? "L" : "M"}${X(thumb.t_s[i]).toFixed(1)} ${y.toFixed(1)}`;
  }).join("");
  return svg("svg", { class: "spark", viewBox: "0 0 64 34", "aria-hidden": "true" },
    svg("path", { d, fill: "none", stroke: "var(--flow)", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round" }));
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
    renderList();
    return;
  }
  renderList();
  refreshList(); // a shot may have arrived or been matched while you were away
}

const onList = () => !location.hash && state.shots;
let refreshing = false;

/** Fetch the newest page again and redraw the list only if something changed. */
async function refreshList() {
  if (!onList() || refreshing || document.visibilityState !== "visible") return;
  refreshing = true;
  try {
    const { shots: fresh } = await api(`shots?limit=${PAGE}`);
    if (!onList()) return;
    // Keep the older pages already loaded with "Vis ældre shots".
    const oldest = fresh.length === PAGE ? fresh[fresh.length - 1].id : 0;
    const merged = fresh.concat(state.shots.filter((s) => s.id < oldest));
    if (JSON.stringify(merged) === JSON.stringify(state.shots)) return;
    state.shots = merged;
    if (fresh.length < PAGE) state.more = false;
    renderList(false);
  } catch {
    // A refresh in the background stays quiet; the next one tries again.
  } finally {
    refreshing = false;
  }
}

function weekLine(shots) {
  const weekAgo = Date.now() - 7 * 864e5;
  const week = shots.filter((s) => new Date(s.started_at).getTime() >= weekAgo);
  if (!week.length) return el("p", { text: "Ingen shots de seneste 7 dage." });
  // Time is the machine's pump time, so only matched shots count towards it.
  const seconds = median(week.map(machineSeconds));
  return el("p", { class: "num" },
    el("b", { text: `${week.length} shots` }), " denne uge · median ",
    el("b", { text: unit(median(week.map((s) => s.yield_g)), "g") }),
    seconds == null ? null : [" på ", el("b", { text: unit(seconds, "s", 0) })]);
}

/** "Dage | Kaffer" under the greeting: the two ways to look at all shots. */
function viewSwitch(active) {
  const item = (key, href, text) => el("a", {
    class: `seg${active === key ? " on" : ""}`, href, text,
    "aria-current": active === key ? "page" : null,
  });
  return el("nav", { class: "segmented", "aria-label": "Visning" },
    item("days", "#", "Dage"), item("coffees", "#kaffer", "Kaffer"));
}

/** Shots under a heading per day, newest first. */
function byDay(shots, options) {
  const nodes = [];
  let day = null;
  let group = null;
  for (const shot of shots) {
    if (dayKey(shot.started_at) !== day) {
      day = dayKey(shot.started_at);
      nodes.push(el("h2", { class: "day", text: dayLabel(shot.started_at) }));
      group = el("div", { class: "list" });
      nodes.push(group);
    }
    group.append(card(shot, options));
  }
  return nodes;
}

function renderList(animate = true) {
  state.back = "";
  const shots = state.shots;
  const head = el("div", { class: "greeting" },
    el("h2", { text: greeting() }),
    shots.length ? weekLine(shots) : null,
    viewSwitch("days"));
  if (!shots.length) {
    render(head, el("div", { class: "empty" },
      el("p", { text: "Ingen shots endnu." }),
      el("p", { text: "Når broen har uploadet det første shot fra vægten, dukker det op her." })));
    return;
  }
  const nodes = [head, ...byDay(shots)];
  if (state.more) {
    nodes.push(el("button", {
      class: "secondary more", type: "button", text: "Vis ældre shots",
      onclick: async (event) => {
        event.target.disabled = true;
        try { await loadShots(true); renderList(); } catch (err) { showError(err); }
      },
    }));
  }
  (animate ? render : rerender)(...nodes);
}

/** One shot in a list. In a coffee's own list the coffee's name is left out (showCoffee: false). */
function card(shot, { showCoffee = true } = {}) {
  const selected = state.selected.has(shot.id);
  // The line under time and coffee: the grind, then the first line of the notes or the ratio.
  const note = (shot.notes || "").split("\n")[0].trim();
  const rest = note ? el("em", { text: note }) : ratio(shot);
  const grind = shot.grind ? `kværn ${shot.grind}` : null;
  const time = shotTime(shot);
  return el("a", {
    class: `card${selected ? " selected" : ""}`, href: `#shot-${shot.id}`,
    "aria-pressed": state.comparing ? String(selected) : null,
    onclick: (event) => {
      if (!state.comparing) return;
      event.preventDefault();
      toggleSelected(shot.id);
      event.currentTarget.classList.toggle("selected", state.selected.has(shot.id));
      event.currentTarget.setAttribute("aria-pressed", String(state.selected.has(shot.id)));
    },
  },
  spark(shot.thumb),
  el("div", { class: "mid" },
    el("span", { class: "when num" }, showCoffee ? `${clock(shot.started_at)} · ${shot.coffee || "Ingen kaffe"}` : clock(shot.started_at),
      shot.starred ? el("span", { class: "star-mark", title: "Bedste shot af kaffen", text: " ★" }) : null),
    grind || rest ? el("span", { class: "sub num" }, grind, grind && rest ? " · " : null, rest) : null),
  el("div", { class: "right num" },
    el("span", { class: "yield" }, num(shot.yield_g), el("small", { text: "g" })),
    el("span", { class: `time${time.fromScale ? " scale" : ""}`, text: time.text })));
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

/** Chart markers in seconds from first drops: pump start, first drops and pump stop. */
function markersFor(shot) {
  const marks = [{ x: 0, label: "første dråbe" }];
  const tl = shot.timeline;
  const pump = tl ? tl.first_drops_s : shot.machine && shot.machine.pump_to_first_drops_s;
  if (pump != null) marks.push({ x: -pump, label: "pumpe", cls: "pump", row: 1 });
  if (tl) marks.push({ x: tl.pump_stop_s - tl.first_drops_s, label: "stop", cls: "pump", row: 1, anchor: "end" });
  return marks;
}

/**
 * The machine's view of the shot, in seconds from pump start: a thin track with the four
 * moments on it, the numbers under it, and what dripped in after the pump stopped.
 */
function timelineStrip(shot) {
  const tl = shot.timeline;
  if (!tl) return null;
  const end = Math.max(tl.flow_end_s || 0, tl.pump_stop_s, 1);
  const pos = (t) => `${Math.min(100, Math.max(0, (t / end) * 100)).toFixed(1)}%`;
  const moments = [
    ["pumpe", 0, "pump"], ["dråbe", tl.first_drops_s, ""], ["stop", tl.pump_stop_s, "pump"],
    tl.flow_end_s != null ? ["færdig", tl.flow_end_s, "end"] : null,
  ].filter(Boolean).sort((a, b) => a[1] - b[1]); // the flow can end before the pump stops
  const track = el("div", { class: "track", "aria-hidden": "true" },
    el("span", { class: "seg-pre", style: { left: "0%", width: pos(tl.first_drops_s) } }),
    el("span", { class: "seg-main", style: { left: pos(tl.first_drops_s), width: `calc(${pos(tl.pump_stop_s)} - ${pos(tl.first_drops_s)})` } }),
    moments.map(([, t, cls]) => el("i", { class: cls, style: { left: pos(t) } })));
  const extra = tl.after_pump_stop_g != null ? `${unit(tl.after_pump_stop_g, "g")} efter stop` : "";
  return el("section", { class: "timeline", "aria-label": "Maskinens tidslinje" },
    track,
    el("div", { class: "moments num" },
      moments.map(([label, t]) => el("span", {}, el("small", { text: label }), unit(t, "s")))),
    extra ? el("p", { class: "after num", text: extra }) : null);
}

/** "★ Bedste": marks this shot as the coffee's best, which other shots of it are drawn against. */
function starButton(shot) {
  if (!shot.coffee) return null;
  return el("button", {
    class: `star${shot.starred ? " on" : ""}`, type: "button", "aria-pressed": String(shot.starred),
    title: shot.starred ? "Fjern som bedste shot" : `Markér som bedste ${shot.coffee}-shot`,
    onclick: async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        await api(`shots/${shot.id}`, {
          method: "PATCH", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ starred: !shot.starred }),
        });
        state.shots = null; // the star moves between shots: fetch the list again
        buzz();
        await showShot(shot.id);
      } catch (err) {
        button.disabled = false;
        button.title = err.message;
      }
    },
  }, shot.starred ? "★ Bedste" : "☆ Bedste");
}

/** Under the chart: the best shot of the coffee, whose curve is the dashed one. Tap to hide. */
function ghostToggle(best, box) {
  let hidden = false;
  try { hidden = localStorage.getItem(GHOST_KEY) === "off"; } catch { /* storage may be off */ }
  box.classList.toggle("hide-ghost", hidden);
  const button = el("button", {
    class: "ghost-toggle num", type: "button", "aria-pressed": String(!hidden),
    onclick: () => {
      hidden = !hidden;
      box.classList.toggle("hide-ghost", hidden);
      button.setAttribute("aria-pressed", String(!hidden));
      try { localStorage.setItem(GHOST_KEY, hidden ? "off" : "on"); } catch { /* ignore */ }
    },
  },
  el("i", { "aria-hidden": "true" }),
  `bedste: ${unit(best.yield_g, "g")}`, best.grind ? ` · kværn ${best.grind}` : null,
  ` · ${shortDayFormat.format(new Date(best.started_at))}`);
  return el("div", { class: "ghost-row" }, button,
    el("a", { class: "ghost-open", href: `#shot-${best.id}`, text: "Åbn" }));
}

function stat(label, value, note) {
  return el("div", { class: "stat" }, el("span", { text: label }), el("b", { class: "num", text: value }),
    note ? el("small", { text: note }) : null);
}

function hero(shot) {
  const from = shot.dose_g
    ? el("span", { class: "from num" }, "fra ", el("b", { text: unit(shot.dose_g, "g") }), " · ", el("b", { text: ratio(shot) }))
    : el("span", { class: "from" }, "Tilføj dosis for at se ratio");
  return el("section", { class: "hero" },
    el("div", { class: "big" },
      el("span", { class: "yield num" }, num(shot.yield_g), el("small", { text: "g" })),
      el("div", { class: "side" }, from)),
    el("div", { class: "meta-row" },
      // Each part stays on one line, so a wrap falls between parts, not inside "kværn 8,3".
      el("div", { class: "meta num" },
        shot.coffee ? el("b", { text: shot.coffee }) : el("span", { text: "Ingen kaffe" }),
        [shot.roaster, shot.grind ? `kværn ${shot.grind}` : null, shotTime(shot, 1).text]
          .filter(Boolean).flatMap((part) => [" ", el("span", { text: `· ${part}` })])),
      starButton(shot)));
}

async function showShot(id) {
  setBar("Shot", { back: true });
  render(el("p", { class: "empty", text: "Henter shot…" }));
  const shot = await api(`shots/${id}`);
  setBar(shotTitle(shot), { back: true });
  const c = shot.curve;
  const m = shot.machine;
  const series = [{ t: c.t_s, w: c.weight_g, f: c.flow_gps }];
  if (shot.best) series.unshift({ t: shot.best.curve.t_s, w: shot.best.curve.weight_g, ghost: true });
  const box = chart({ series, markers: markersFor(shot), animate: true });
  render(
    hero(shot),
    box,
    shot.best ? ghostToggle(shot.best, box) : null,
    timelineStrip(shot),
    el("div", { class: "legend" },
      el("span", {}, el("i", { style: { background: "var(--weight)" } }), "vægt"),
      el("span", {}, el("i", { class: "area", style: { background: "var(--flow)" } }), "flow"),
      el("span", { text: "sekunder fra første dråbe" })),
    el("div", { class: "stats" },
      stat("Hovedflow", unit(shot.main_flow_gps, "g/s"), "10–90 % af udbyttet"),
      stat("Topflow", unit(shot.peak_flow_gps, "g/s")),
      stat("Gns. flow", unit(shot.mean_flow_gps, "g/s")),
      stat("Vægtens tid", unit(shot.flow_duration_s, "s"), "fra første dråbe"),
      // From the matched machine shot; left out until the shot is matched.
      m && m.pump_to_first_drops_s != null ? stat("Til første dråbe", unit(m.pump_to_first_drops_s, "s"), "fra pumpestart") : null,
      m && m.target_temperature != null ? stat("Temperatur", unit(m.target_temperature, "°C", 0), "indstillet") : null),
    machineLine(shot),
    el("h2", { class: "section-title", text: "Noter" }),
    notesForm(shot),
    m ? null : deleteControl(shot),
  );
}

function machineLine(shot) {
  if (shot.machine) {
    return el("p", { class: "machine" }, el("span", { class: "pill", text: "Parret" }),
      `med maskinens shot kl. ${clock(shot.machine.time)}`);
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

/**
 * A field whose grey placeholder is "som sidst": nothing is saved from it as it stands, but
 * touching the field turns it into the real value, ready to edit instead of typing over.
 */
function hinted(input, hint) {
  const set = (value) => {
    input.placeholder = value == null ? "" : value;
    input.dataset.hint = value == null ? "" : value;
  };
  set(hint);
  input.addEventListener("focus", () => {
    if (input.value !== "" || !input.dataset.hint) return;
    input.value = input.dataset.hint;
    input.dispatchEvent(new Event("input"));
    // Caret at the end, after the browser has placed it where the tap was.
    requestAnimationFrame(() => input.setSelectionRange(input.value.length, input.value.length));
  });
  return set;
}

function notesForm(shot) {
  const hints = shot.hints || {};
  const prev = hints.previous || {};
  const grindByCoffee = hints.grind_by_coffee || {};
  const roasterByCoffee = hints.roaster_by_coffee || {};
  const status = el("span", { class: "status", role: "status" });
  const field = (id, attrs) => el("input", { id, name: id, autocomplete: "off", autocapitalize: "words", ...attrs });
  const roaster = field("roaster", { list: "roasters", maxlength: 200, value: shot.roaster || "" });
  const coffee = field("coffee", { list: "coffees", maxlength: 200, value: shot.coffee || "" });
  const grind = field("grind", { inputmode: "decimal", maxlength: 40, autocapitalize: "off", value: shot.grind || "" });
  const dose = field("dose", { inputmode: "decimal", value: shot.dose_g == null ? "" : num(shot.dose_g) });
  hinted(coffee, prev.coffee);
  hinted(dose, prev.dose_g == null ? null : num(prev.dose_g));
  const setGrindHint = hinted(grind, null);
  const setRoasterHint = hinted(roaster, prev.roaster);
  // Grind follows the coffee: the last grind used for the coffee in the field (or its hint).
  // A known coffee also suggests its roaster.
  const follow = () => {
    const name = coffee.value.trim() || coffee.dataset.hint;
    setGrindHint(grindByCoffee[name]);
    setRoasterHint(roasterByCoffee[name] || prev.roaster);
  };
  coffee.addEventListener("input", follow);
  follow();
  const notes = el("textarea", { id: "notes", name: "notes", maxlength: 2000, placeholder: "Smag, hvad du vil prøve næste gang" });
  notes.value = shot.notes || "";
  const save = el("button", { class: "primary", type: "submit", text: "Gem" });
  const label = (input, text) => el("label", { for: input.id }, text, input);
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
          body: JSON.stringify({
            roaster: roaster.value, coffee: coffee.value, grind: grind.value,
            dose_g: doseValue, notes: notes.value,
          }),
        });
        if (state.shots) {
          const i = state.shots.findIndex((s) => s.id === shot.id);
          if (i >= 0) state.shots[i] = { ...updated, thumb: state.shots[i].thumb };
        }
        buzz();
        // Dose changes the ratio in the hero: redraw the shot.
        await showShot(shot.id);
        return;
      } catch (err) {
        status.textContent = err.message;
      }
      save.disabled = false;
    },
  },
  el("div", { class: "row" }, label(roaster, "Risteri"), label(coffee, "Kaffe")),
  el("div", { class: "row" }, label(grind, "Kværn"), label(dose, "Dosis (g)")),
  el("datalist", { id: "roasters" }, (hints.roasters || []).map((v) => el("option", { value: v }))),
  el("datalist", { id: "coffees" }, (hints.coffees || []).map((v) => el("option", { value: v }))),
  label(notes, "Noter"),
  el("div", { class: "actions" }, save, status));
}

/** A quiet "Slet shot" that asks once more inline. Only unmatched shots get it. */
function deleteControl(shot) {
  const box = el("div", { class: "delete" });
  const ask = () => box.replaceChildren(
    el("span", { text: "Slet shottet for altid?" }),
    el("button", {
      class: "danger", type: "button", text: "Slet",
      onclick: async (event) => {
        event.target.disabled = true;
        try {
          await api(`shots/${shot.id}`, { method: "DELETE" });
          if (state.shots) state.shots = state.shots.filter((s) => s.id !== shot.id);
          state.selected.delete(shot.id);
          buzz();
          location.hash = "";
        } catch (err) {
          box.replaceChildren(el("span", { class: "status", text: err.message }));
        }
      },
    }),
    el("button", { class: "link", type: "button", text: "Fortryd", onclick: idle }));
  const idle = () => box.replaceChildren(
    el("button", { class: "link danger-text", type: "button", text: "Slet shot", onclick: ask }));
  idle();
  return box;
}

// ------------------------------------------------------------------ coffees

function relativeDay(iso) {
  const label = dayLabel(iso);
  return label === "I dag" || label === "I går" ? label.toLowerCase() : shortDayFormat.format(new Date(iso));
}
const coffeeHash = (name) => `#kaffe-${encodeURIComponent(name)}`;

async function showCoffees() {
  setBar("Shots");
  state.back = "#kaffer";
  render(el("p", { class: "empty", text: "Henter kaffer…" }));
  const { coffees } = await api("coffees");
  const head = el("div", { class: "greeting" }, el("h2", { text: "Kaffer" }), viewSwitch("coffees"));
  if (!coffees.length) {
    render(head, el("div", { class: "empty" },
      el("p", { text: "Ingen kaffer endnu." }),
      el("p", { text: "Skriv kaffen på et shot, så samles dets shots her." })));
    return;
  }
  render(head, el("div", { class: "list" }, coffees.map((c) => el("a", { class: "coffee-row", href: coffeeHash(c.coffee) },
    el("div", { class: "mid" },
      el("span", { class: "name" }, c.coffee, c.best_id ? el("span", { class: "star-mark", text: " ★" }) : null),
      el("span", { class: "sub num", text: [c.roaster, `${c.shots} ${c.shots === 1 ? "shot" : "shots"}`, c.grind ? `kværn ${c.grind}` : null].filter(Boolean).join(" · ") })),
    el("span", { class: "last", text: relativeDay(c.last_at) }),
    el("span", { class: "chev", "aria-hidden": "true", text: "›" })))));
}

async function showCoffee(name) {
  setBar(name, { back: true });
  render(el("p", { class: "empty", text: "Henter shots…" }));
  const { shots } = await api(`shots?limit=100&coffee=${encodeURIComponent(name)}`);
  state.back = coffeeHash(name);
  const roaster = shots.map((s) => s.roaster).find(Boolean);
  const best = shots.find((s) => s.starred);
  const summary = [roaster, `${shots.length} ${shots.length === 1 ? "shot" : "shots"}`,
    shots.length ? `siden ${shortDayFormat.format(new Date(shots[shots.length - 1].started_at))}` : null];
  render(
    el("div", { class: "greeting" }, el("h2", { text: name }), el("p", { class: "num", text: summary.filter(Boolean).join(" · ") })),
    best ? [el("h2", { class: "day", text: "Bedste shot" }), el("div", { class: "list" }, card(best, { showCoffee: false }))] : null,
    shots.length ? byDay(shots, { showCoffee: false }) : el("p", { class: "empty", text: "Ingen shots af den kaffe." }));
}

// ------------------------------------------------------------------ compare

async function showCompare(ids) {
  setBar("Sammenligning", { back: true });
  render(el("p", { class: "empty", text: "Henter shots…" }));
  const shots = await Promise.all(ids.map((id) => api(`shots/${id}`)));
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
      row("Hovedflow", (s) => unit(s.main_flow_gps, "g/s")),
      row("Pumpe → dråbe", (s) => unit(s.machine && s.machine.pump_to_first_drops_s, "s")),
      row("Kværn", (s) => s.grind || "–"),
      row("Kaffe", (s) => s.coffee || "–", "wrap")));
  render(
    chart({ series, flow: true }),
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
    else if (hash === "kaffer") await showCoffees();
    else if ((match = /^kaffe-(.+)$/.exec(hash))) await showCoffee(decodeURIComponent(match[1]));
    else if ((match = /^compare-(\d+(?:-\d+){1,3})$/.exec(hash))) await showCompare(match[1].split("-").map(Number));
    else await showList();
  } catch (err) {
    showError(err);
  }
}

document.addEventListener("DOMContentLoaded", () => {
  // Targets were dropped from the app; clear what an earlier version saved on this device.
  try { localStorage.removeItem("shots.targets.v1"); } catch { /* storage may be off */ }
  $("compare-toggle").addEventListener("click", () => setComparing(!state.comparing));
  $("back").addEventListener("click", (event) => {
    event.preventDefault();
    // Back to where the shot was opened from: the day list, the coffees or one coffee.
    const here = location.hash;
    location.hash = here.startsWith("#kaffe-") ? "#kaffer" : (state.back !== here ? state.back : "");
  });
  window.addEventListener("hashchange", route);
  setInterval(refreshList, REFRESH_MS);
  document.addEventListener("visibilitychange", refreshList);
  window.addEventListener("pageshow", refreshList);
  route();
});
