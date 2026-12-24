import { CandlestickSeries, LineSeries, LineStyle, createChart } from "./lightweight-charts-5.4.0/lightweight-charts.mjs";

/**
 * @typedef {import("./lightweight-charts-5.4.0/lightweight-charts.mjs").UTCTimestamp} UTCTimestamp
 * @typedef {import("./markets-contract.mjs").Snapshot} Snapshot
 * @typedef {import("./markets-contract.mjs").MarketSymbol} MarketSymbol
 * @typedef {import("./markets-contract.mjs").Candle} Candle
 * @typedef {import("./markets-contract.mjs").CandleLength} CandleLength
 * @typedef {import("./markets-contract.mjs").Unit} Unit
 */

const SNAPSHOT_URL = "/releases/live/markets.json";
const REFRESH_MS = 60000;
const DELAYED_AFTER_MS = 15 * 60000;
const HEATMAP_WEEKS = 12;
const VISIBLE_BARS = 96;
const TABLE_ROWS = 12;
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const UNITS = {
  usd_per_mile: { title: "Dollars per mile", short: " / mile", per: "per mile" },
  usd_longest_trip: { title: "Dollars for the longest trip", short: " / trip", per: "for the longest trip" },
};

/** @type {Snapshot | null} */
let snapshot = null;
let failed = false;
/** @type {string | null} */
let selectedId = null;
/** @type {CandleLength} */
let length = "m30";
/** @type {Candle[]} */
let bars = [];
let chartKey = "";

/** @param {string} id */
const el = (id) => /** @type {HTMLElement} */ (document.getElementById(id));
/** @param {number} time */
const at = (time) => /** @type {UTCTimestamp} */ (time);
/** @param {number | null} value */
const money = (value) => (value === null ? "–" : `$${value.toFixed(2)}`);
/** @param {Intl.DateTimeFormatOptions} options */
const eastern = (options) => new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", ...options });
const dayTime = eastern({ weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
const dayOnly = eastern({ weekday: "short", month: "short", day: "numeric" });
const timeOnly = eastern({ hour: "numeric", minute: "2-digit" });
const monthOnly = eastern({ month: "short" });
const dateOnly = eastern({ month: "short", day: "numeric" });
/** @param {number} time */
const barLabel = (time) => (length === "d1" ? dayOnly : dayTime).format(time * 1000);
/** @param {string} clock */
function formatClock(clock) {
  const [hour, minute] = clock.split(":").map(Number);
  return `${hour % 12 || 12}:${String(minute).padStart(2, "0")} ${hour < 12 ? "AM" : "PM"}`;
}
/** @param {number} hour */
const hourLabel = (hour) => `${hour % 12 || 12} ${hour < 12 ? "AM" : "PM"}`;
/** @param {number} milliseconds */
const age = (milliseconds) => {
  const minutes = Math.max(0, Math.round(milliseconds / 60000));
  if (minutes < 60) return `${minutes} minute${minutes === 1 ? "" : "s"}`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `${hours} hour${hours === 1 ? "" : "s"}`;
  return `${Math.round(hours / 24)} days`;
};

/**
 * @template {keyof HTMLElementTagNameMap} K
 * @param {K} tag
 * @param {{ className?: string, text?: string }} [options]
 * @param {(Node | string)[]} [children]
 */
const node = (tag, options = {}, children = []) => {
  const made = document.createElement(tag);
  if (options.className) made.className = options.className;
  if (options.text !== undefined) made.textContent = options.text;
  made.append(...children);
  return made;
};

/** @param {number} now @param {number | null} usual */
const deviation = (now, usual) => (usual ? now / usual - 1 : null);
/** @param {number | null} change @param {string} suffix */
const deltaNode = (change, suffix) => {
  const made = node("span");
  if (change === null) {
    made.textContent = "No usual price for this time";
    return made;
  }
  const direction = Math.abs(change) < 0.005 ? "flat" : change > 0 ? "up" : "down";
  made.dataset.direction = direction;
  made.append(node("span", { className: "delta-mark", text: direction === "up" ? "▲" : direction === "down" ? "▼" : "■" }), `${change > 0 ? "+" : ""}${Math.round(change * 100)}%${suffix}`);
  return made;
};

/** @param {Snapshot} data */
const unitText = (data) => UNITS[data.unit];
/** @param {MarketSymbol} symbol */
const hoursText = (symbol) => (symbol.tolled_hours ? `Weekdays ${formatClock(symbol.tolled_hours.start)} to ${formatClock(symbol.tolled_hours.end)}` : null);

const chart = createChart(el("chart"), {
  autoSize: true,
  layout: { background: { color: "#ffffff" }, textColor: "#63736d", fontSize: 11, fontFamily: getComputedStyle(document.documentElement).fontFamily },
  grid: { vertLines: { visible: false }, horzLines: { color: "#eef1ee" } },
  rightPriceScale: { borderVisible: false },
  timeScale: {
    borderColor: "#dce4de",
    timeVisible: true,
    secondsVisible: false,
    rightOffset: 4,
    tickMarkFormatter: (/** @type {UTCTimestamp} */ time, /** @type {number} */ kind) => {
      const moment = time * 1000;
      if (kind === 3 || kind === 4) return timeOnly.format(moment);
      if (kind === 1 || kind === 0) return monthOnly.format(moment);
      return dateOnly.format(moment);
    },
  },
  localization: { priceFormatter: money, timeFormatter: (/** @type {UTCTimestamp} */ time) => barLabel(time) },
});
const usualSeries = chart.addSeries(LineSeries, { color: "#63736d", lineWidth: 1, lineStyle: LineStyle.Dashed, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
const candleSeries = chart.addSeries(CandlestickSeries, { upColor: "#ffffff", borderUpColor: "#00918c", wickUpColor: "#00918c", downColor: "#b8434f", borderDownColor: "#b8434f", wickDownColor: "#b8434f" });
const averageSeries = chart.addSeries(LineSeries, { color: "#b07a1e", lineWidth: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });

const showLatest = () => chart.timeScale().setVisibleLogicalRange({ from: bars.length - VISIBLE_BARS, to: bars.length + 3 });
let sized = false;
chart.timeScale().subscribeSizeChange((width) => {
  if (sized || !width || !bars.length) return;
  sized = true;
  showLatest();
});

chart.timeScale().subscribeVisibleLogicalRangeChange((range) => {
  if (range) el("chart").dataset.range = `${range.from.toFixed(1)},${range.to.toFixed(1)}`;
});

const stale = () => snapshot !== null && !snapshot.simulated && Date.now() - new Date(snapshot.generated_at).getTime() > DELAYED_AFTER_MS;

/** @param {MarketSymbol} symbol */
const isLive = (symbol) => symbol.priced_now && !stale();

const selected = () => {
  const found = snapshot?.symbols.find((symbol) => symbol.id === selectedId);
  return /** @type {MarketSymbol} */ (found ?? snapshot?.symbols.find(isLive) ?? snapshot?.symbols[0]);
};

/** @param {MarketSymbol} symbol */
const idleText = (symbol) => (symbol.priced_now ? "Last known" : hoursText(symbol) ? "Not tolled now" : "Not priced now");

/** @param {Candle | undefined} bar */
const showReadout = (bar) => {
  if (!bar) {
    el("readout").replaceChildren(node("span", { text: "No prices in this period yet" }));
    return;
  }
  /** @type {[string, number | null][]} */
  const fields = [["Open", bar.open], ["High", bar.high], ["Low", bar.low], ["Close", bar.close], ["Average", bar.average], ["Usual", bar.usual]];
  el("readout").replaceChildren(node("span", { text: barLabel(bar.time) }), ...fields.map(([label, value]) => node("span", { text: label }, [node("b", { text: money(value) })])));
};

const renderTable = () => {
  el("candle-rows").replaceChildren(...bars.slice(-TABLE_ROWS).reverse().map((bar) => node("tr", {}, [
    node("td", { text: barLabel(bar.time) }),
    ...[bar.open, bar.high, bar.low, bar.close, bar.average, bar.usual].map((value) => node("td", { text: money(value) })),
  ])));
};

const renderChart = () => {
  const symbol = selected();
  const key = `${symbol.id}:${length}`;
  const range = chart.timeScale().getVisibleLogicalRange();
  const previous = bars;
  bars = symbol.candles[length];
  candleSeries.setData(bars.map((bar) => ({ time: at(bar.time), open: bar.open, high: bar.high, low: bar.low, close: bar.close })));
  averageSeries.setData(bars.flatMap((bar) => (bar.average === null ? [] : [{ time: at(bar.time), value: bar.average }])));
  usualSeries.setData(bars.flatMap((bar) => (bar.usual === null ? [] : [{ time: at(bar.time), value: bar.usual }])));
  if (key !== chartKey || !range || !previous.length) {
    showLatest();
  } else {
    const span = range.to - range.from;
    const gap = previous.length - range.to;
    if (gap >= -4) {
      chart.timeScale().setVisibleLogicalRange({ from: bars.length - gap - span, to: bars.length - gap });
    } else {
      const anchor = bars.findIndex((bar) => bar.time === previous[Math.max(0, Math.round(range.from))]?.time);
      const from = anchor < 0 ? range.from : anchor;
      chart.timeScale().setVisibleLogicalRange({ from, to: from + span });
    }
  }
  chartKey = key;
  const data = /** @type {Snapshot} */ (snapshot);
  el("chart-title").textContent = `${symbol.code} · ${symbol.name}`;
  const hours = hoursText(symbol);
  const detail = hours ? `Tolled ${hours.replace(/^Weekdays/, "weekdays")}, so the chart skips the hours between` : "Priced whenever its direction is open";
  const history = isLive(symbol) ? "" : symbol.priced_now ? ". Feed delayed: showing the last known prices" : `. ${idleText(symbol)}: showing history`;
  el("chart-subtitle").textContent = `${unitText(data).title} · ${detail}${history}`;
  showReadout(bars[bars.length - 1]);
  renderTable();
};

chart.subscribeCrosshairMove((param) => {
  const bar = param.time === undefined ? undefined : bars.find((candidate) => candidate.time === param.time);
  showReadout(bar ?? bars[bars.length - 1]);
});

/** @param {number[]} values */
const sparkPath = (values) => {
  const low = Math.min(...values);
  const span = Math.max(...values) - low || 1;
  return values.map((value, index) => `${index ? "L" : "M"}${(2 + (index / Math.max(values.length - 1, 1)) * 80).toFixed(1)} ${(31 - ((value - low) / span) * 28).toFixed(1)}`).join(" ");
};

const renderTape = () => {
  const data = /** @type {Snapshot} */ (snapshot);
  const units = unitText(data);
  el("tape").replaceChildren(...data.symbols.map((symbol) => {
    const live = isLive(symbol);
    const last = symbol.last;
    const hours = hoursText(symbol);
    const tile = node("button", { className: "tile" });
    tile.type = "button";
    tile.dataset.open = String(live);
    tile.dataset.focusKey = `tile:${symbol.id}`;
    tile.setAttribute("aria-pressed", String(symbol.id === selectedId));
    tile.setAttribute("aria-label", `${symbol.name}, ${live && last ? `${money(last.value)} ${units.per}` : `${idleText(symbol).toLowerCase()}${last ? `, last price ${money(last.value)}` : ""}`}`);
    const spark = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    spark.setAttribute("class", "tile-spark");
    spark.setAttribute("viewBox", "0 0 84 34");
    spark.setAttribute("aria-hidden", "true");
    const closes = symbol.candles.m30.slice(-36).map((bar) => bar.close);
    if (closes.length) {
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("d", sparkPath(closes));
      spark.append(path);
    }
    tile.append(
      node("span", { className: "tile-code", text: symbol.code }),
      node("span", { className: "tile-state", text: live ? "Live" : idleText(symbol) }),
      node("span", { className: "tile-last", text: last ? money(last.value) : "–" }, [node("small", { text: live ? units.short : " last" })]),
      spark,
      node("span", { className: "tile-delta" }, [live && last ? deltaNode(deviation(last.value, symbol.usual_now), " vs usual") : symbol.priced_now ? "Waiting for a fresh price" : hours ?? "Direction closed or no recent price"]),
    );
    tile.addEventListener("click", () => select(symbol.id));
    return tile;
  }));
};

const renderMovers = () => {
  const data = /** @type {Snapshot} */ (snapshot);
  const codes = new Map(data.symbols.map((symbol) => [symbol.id, symbol.code]));
  el("mover-rows").replaceChildren(...data.movers.map((trip) => {
    const change = deviation(trip.price, trip.usual);
    const cell = node("div", { className: "deviation" });
    const bar = node("span", { className: "deviation-bar" });
    bar.style.width = `${Math.min(Math.abs(change ?? 0), 0.5) * 100}%`;
    const label = deltaNode(change, "");
    cell.dataset.direction = label.dataset.direction ?? "flat";
    cell.append(node("span", { className: "deviation-track" }, [bar]), label);
    return node("tr", {}, [
      node("td", { text: `${trip.from} → ${trip.to}` }, [node("small", { text: `${codes.get(trip.symbol)}${trip.distance_miles === null ? "" : ` · ${trip.distance_miles} mi`}` })]),
      node("td", { className: "num", text: money(trip.price) }),
      node("td", { className: "num", text: money(trip.usual) }),
      node("td", {}, [cell]),
    ]);
  }));
  if (!data.movers.length) el("mover-rows").replaceChildren(node("tr", {}, [node("td", { text: "No corridor is priced right now." })]));
};

const renderHeatmap = () => {
  const data = /** @type {Snapshot} */ (snapshot);
  const symbol = selected();
  const grid = symbol.heatmap;
  const peak = Math.max(0, ...grid.flat().map((value) => value ?? 0)) || 1;
  const head = node("tr", {}, [node("td", { className: "heat-corner" }), ...Array.from({ length: 8 }, (_, index) => {
    const cell = node("th", { text: hourLabel(index * 3) });
    cell.colSpan = 3;
    cell.scope = "colgroup";
    return cell;
  })]);
  const rows = WEEKDAYS.map((day, index) => {
    const label = node("th", { text: day });
    label.scope = "row";
    return node("tr", {}, [label, ...grid[index].map((value, hour) => {
      const text = `${day} ${hourLabel(hour)}: ${value === null ? "not priced" : `${money(value)} ${unitText(data).per}`}`;
      const cell = node("td", {}, [node("span", { className: "sr-only", text })]);
      cell.title = text;
      if (value === null) cell.dataset.closed = "";
      else cell.style.setProperty("--level", String(Math.round((value / peak) * 100)));
      return cell;
    })]);
  });
  el("heatmap").replaceChildren(node("thead", {}, [head]), node("tbody", {}, rows));
  el("heat-subtitle").textContent = `${symbol.code} · Average ${unitText(data).title.toLowerCase()} by hour, last ${Math.min(HEATMAP_WEEKS, Math.max(1, Math.round(data.pipeline.history_days / 7)))} weeks`;
  el("scale-high").textContent = money(peak);
};

const renderStrip = () => {
  const symbol = selected();
  const live = isLive(symbol);
  const segments = symbol.stretches;
  const peak = Math.max(0.01, ...segments.map((segment) => segment.price));
  const contiguous = segments.every((segment, index) => index === 0 || segment.from === segments[index - 1].to);
  const items = segments.map((segment) => {
    const item = node("li", {}, [
      node("span", { className: "strip-price", text: money(segment.price) }),
      node("span", { className: "strip-line" }),
      node("span", { className: "strip-name", text: contiguous ? segment.from : `${segment.from} → ${segment.to}` }),
    ]);
    item.style.setProperty("--miles", "1");
    item.style.setProperty("--weight", (segment.price / peak).toFixed(2));
    return item;
  });
  if (segments.length && contiguous) {
    const end = node("li", {}, [node("span", { className: "strip-price", text: "" }), node("span", { className: "strip-line" }), node("span", { className: "strip-name", text: segments[segments.length - 1].to })]);
    end.style.setProperty("--weight", "0");
    items.push(end);
  }
  el("strip").dataset.contiguous = String(contiguous);
  el("strip").replaceChildren(...items);
  el("strip-subtitle").textContent = live ? `${symbol.code} · Current toll for each stretch, in travel order` : `${symbol.code} · ${symbol.priced_now ? "Last known toll for each stretch, in travel order" : hoursText(symbol) ? "Not tolled right now" : "Not priced right now"}`;
};

const renderPipeline = () => {
  const data = /** @type {Snapshot} */ (snapshot);
  const health = data.pipeline;
  /** @type {[string, string][]} */
  const facts = [
    ["Source", data.simulated ? "Simulated feed" : "Express-lane toll feeds"],
    ["Last poll", health.last_poll_at ? dayTime.format(new Date(health.last_poll_at)) : "–"],
    ["Polls today", `${health.polls_received_today} of ${health.polls_expected_today} expected`],
    ["Load delay", health.ingest_delay_seconds === null ? "–" : `${health.ingest_delay_seconds} s`],
    ["History", `${health.history_days} days`],
  ];
  el("pipeline").replaceChildren(...facts.map(([term, value]) => node("div", {}, [node("dt", { text: term }), node("dd", { text: value })])));
};

const renderBanner = () => {
  const banner = el("banner");
  const state = el("feed-state");
  const error = el("feed-error");
  error.hidden = snapshot !== null || !failed;
  el("market-body").hidden = snapshot === null;
  /** @type {string[]} */
  const notes = [];
  if (!snapshot) {
    banner.hidden = true;
    state.hidden = failed;
    state.textContent = "Loading toll prices…";
    return;
  }
  const generated = new Date(snapshot.generated_at);
  const behind = Date.now() - generated.getTime();
  const delayed = stale();
  banner.hidden = false;
  banner.dataset.simulated = String(snapshot.simulated);
  banner.replaceChildren(snapshot.simulated
    ? node("strong", { text: "Simulated prices" })
    : node("strong", { text: "As of " }, [dayTime.format(generated) + " ET"]));
  if (snapshot.simulated) banner.append(` · Not real tolls · Snapshot from ${dayTime.format(generated)} ET`);
  if (delayed) notes.push(`Feed delayed: this snapshot is ${age(behind)} old`);
  if (failed) notes.push(`Feed unavailable: showing the last good snapshot from ${dayTime.format(generated)} ET`);
  state.hidden = notes.length === 0;
  state.dataset.delayed = String(delayed);
  state.dataset.unavailable = String(failed);
  state.textContent = notes.join(" · ");
};

const render = () => {
  const focus = /** @type {HTMLElement | null} */ (document.activeElement)?.dataset?.focusKey;
  const revealing = snapshot !== null && el("market-body").hidden;
  renderBanner();
  if (snapshot) {
    const symbol = selected();
    selectedId = symbol.id;
    el("subtitle").textContent = `Northern Virginia express lanes · ${unitText(snapshot).title}`;
    renderChart();
    renderTape();
    renderMovers();
    renderHeatmap();
    renderStrip();
    renderPipeline();
    if (revealing && location.hash === "#dock") el("dock").scrollIntoView();
  }
  if (focus) /** @type {HTMLElement | null} */ (document.querySelector(`[data-focus-key="${focus}"]`))?.focus();
};

/** @param {string} id */
const select = (id) => {
  selectedId = id;
  render();
};

for (const button of /** @type {NodeListOf<HTMLButtonElement>} */ (el("intervals").querySelectorAll("button"))) {
  button.addEventListener("click", () => {
    length = /** @type {CandleLength} */ (button.dataset.length);
    for (const other of el("intervals").querySelectorAll("button")) other.setAttribute("aria-pressed", String(other === button));
    if (snapshot) renderChart();
  });
}

const shell = /** @type {HTMLElement} */ (document.querySelector(".market-shell"));
const dockToggle = el("dock-toggle");
dockToggle.addEventListener("click", () => {
  const closed = shell.dataset.dock !== "closed";
  shell.dataset.dock = closed ? "closed" : "open";
  dockToggle.setAttribute("aria-expanded", String(!closed));
  dockToggle.textContent = closed ? "Ask TollChat" : "Hide";
});

/** @param {unknown} value @returns {value is Snapshot} */
const usable = (value) => typeof value === "object" && value !== null && /** @type {{ schema_version?: unknown }} */ (value).schema_version === 1 && Array.isArray(/** @type {{ symbols?: unknown }} */ (value).symbols);

const load = async () => {
  try {
    const response = await fetch(SNAPSHOT_URL, { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const body = await response.json();
    if (!usable(body)) throw new Error("not a markets snapshot");
    snapshot = body;
    failed = false;
  } catch {
    failed = true;
  }
  render();
};

dockToggle.dataset.ready = "true";
render();
load();
setInterval(load, REFRESH_MS);
