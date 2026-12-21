import { CandlestickSeries, LineSeries, LineStyle, createChart } from "./lightweight-charts-5.4.0/lightweight-charts.mjs";
import { createFeed, isOpen } from "./markets-feed.mjs";

/**
 * @typedef {import("./lightweight-charts-5.4.0/lightweight-charts.mjs").UTCTimestamp} UTCTimestamp
 * @typedef {import("./markets-feed.mjs").MarketSymbol} MarketSymbol
 * @typedef {{ time: number, open: number, high: number, low: number, close: number, average: number | null, usual: number | null }} Bar
 */

const STEP_MS = 1500;
const AVERAGE_BARS = 20;
const VISIBLE_BARS = 96;
const DAY = 86400;
const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const HEAT_ROWS = [1, 2, 3, 4, 5, 6, 0];

const feed = createFeed();
let selected = feed.symbols[0];
let interval = 1800;
let paused = matchMedia("(prefers-reduced-motion: reduce)").matches;
/** @type {Bar[]} */
let bars = [];

/** @param {string} id */
const el = (id) => /** @type {HTMLElement} */ (document.getElementById(id));
/** @param {number} time */
const at = (time) => /** @type {UTCTimestamp} */ (time);
/** @param {number | null} value */
const money = (value) => (value === null ? "–" : `$${value.toFixed(2)}`);
/** @param {Intl.DateTimeFormatOptions} options */
const formatter = (options) => new Intl.DateTimeFormat("en-US", { timeZone: "UTC", ...options });
const dayTime = formatter({ weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
const dayOnly = formatter({ weekday: "short", month: "short", day: "numeric" });
const timeOnly = formatter({ hour: "numeric", minute: "2-digit" });
/** @param {number} time */
const barLabel = (time) => (interval === DAY ? dayOnly : dayTime).format(time * 1000);
/** @param {number} minute */
const minuteLabel = (minute) => timeOnly.format(minute * 60000);
/** @param {number} hour */
const hourLabel = (hour) => `${hour % 12 || 12} ${hour < 12 ? "AM" : "PM"}`;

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
    made.textContent = "No usual price for this hour";
    return made;
  }
  const direction = Math.abs(change) < 0.005 ? "flat" : change > 0 ? "up" : "down";
  made.dataset.direction = direction;
  made.append(node("span", { className: "delta-mark", text: direction === "up" ? "▲" : direction === "down" ? "▼" : "■" }), `${change > 0 ? "+" : ""}${Math.round(change * 100)}%${suffix}`);
  return made;
};

const chart = createChart(el("chart"), {
  autoSize: true,
  layout: { background: { color: "#ffffff" }, textColor: "#63736d", fontSize: 11, fontFamily: getComputedStyle(document.documentElement).fontFamily },
  grid: { vertLines: { visible: false }, horzLines: { color: "#eef1ee" } },
  rightPriceScale: { borderVisible: false },
  timeScale: { borderColor: "#dce4de", timeVisible: true, secondsVisible: false, rightOffset: 4 },
  localization: { priceFormatter: money },
});
const usualSeries = chart.addSeries(LineSeries, { color: "#63736d", lineWidth: 1, lineStyle: LineStyle.Dashed, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
const candleSeries = chart.addSeries(CandlestickSeries, { upColor: "#ffffff", borderUpColor: "#00918c", wickUpColor: "#00918c", downColor: "#b8434f", borderDownColor: "#b8434f", wickDownColor: "#b8434f" });
const averageSeries = chart.addSeries(LineSeries, { color: "#b07a1e", lineWidth: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });

/** @param {number} time */
const bucket = (time) => Math.floor(time / interval) * interval;
/** @param {number} index */
const averageAt = (index) => {
  if (index < AVERAGE_BARS - 1) return null;
  let total = 0;
  for (let offset = 0; offset < AVERAGE_BARS; offset += 1) total += bars[index - offset].close;
  return total / AVERAGE_BARS;
};
/** @param {number} time */
const usualAt = (time) => (interval === DAY ? null : feed.usual(selected.id, time));
/** @param {import("./markets-feed.mjs").Tick} tick */
const absorb = (tick) => {
  const time = bucket(tick.time);
  const current = bars[bars.length - 1];
  if (current && current.time === time) {
    current.high = Math.max(current.high, tick.value);
    current.low = Math.min(current.low, tick.value);
    current.close = tick.value;
  } else {
    bars.push({ time, open: tick.value, high: tick.value, low: tick.value, close: tick.value, average: null, usual: usualAt(time) });
  }
};

/** @param {Bar} bar */
const showReadout = (bar) => {
  /** @type {[string, number | null][]} */
  const fields = [["Open", bar.open], ["High", bar.high], ["Low", bar.low], ["Close", bar.close], ["Average", bar.average], ["Usual", bar.usual]];
  el("readout").replaceChildren(node("span", { text: barLabel(bar.time) }), ...fields.map(([label, value]) => node("span", { text: label }, [node("b", { text: money(value) })])));
};

const renderTable = () => {
  el("candle-rows").replaceChildren(...bars.slice(-12).reverse().map((bar) => node("tr", {}, [
    node("td", { text: barLabel(bar.time) }),
    ...[bar.open, bar.high, bar.low, bar.close, bar.average, bar.usual].map((value) => node("td", { text: money(value) })),
  ])));
};

const renderChart = () => {
  bars = [];
  for (const tick of feed.ticks(selected.id)) absorb(tick);
  bars.forEach((bar, index) => { bar.average = averageAt(index); });
  candleSeries.setData(bars.map((bar) => ({ time: at(bar.time), open: bar.open, high: bar.high, low: bar.low, close: bar.close })));
  averageSeries.setData(bars.flatMap((bar) => (bar.average === null ? [] : [{ time: at(bar.time), value: bar.average }])));
  usualSeries.setData(bars.flatMap((bar) => (bar.usual === null ? [] : [{ time: at(bar.time), value: bar.usual }])));
  chart.timeScale().setVisibleLogicalRange({ from: bars.length - VISIBLE_BARS, to: bars.length + 3 });
  el("chart-title").textContent = `${selected.code} · ${selected.name}`;
  el("chart-subtitle").textContent = selected.session
    ? `Dollars per mile · Tolled weekdays ${minuteLabel(selected.session[0])} to ${minuteLabel(selected.session[1])}, so the chart skips the hours between`
    : "Dollars per mile · Priced around the clock";
  showReadout(bars[bars.length - 1]);
  renderTable();
};

const updateChart = () => {
  const ticks = feed.ticks(selected.id);
  absorb(ticks[ticks.length - 1]);
  const bar = bars[bars.length - 1];
  bar.average = averageAt(bars.length - 1);
  candleSeries.update({ time: at(bar.time), open: bar.open, high: bar.high, low: bar.low, close: bar.close });
  if (bar.average !== null) averageSeries.update({ time: at(bar.time), value: bar.average });
  if (bar.usual !== null) usualSeries.update({ time: at(bar.time), value: bar.usual });
  showReadout(bar);
  renderTable();
};

chart.subscribeCrosshairMove((param) => {
  const bar = param.time === undefined ? undefined : bars.find((candidate) => candidate.time === param.time);
  showReadout(bar ?? bars[bars.length - 1]);
});

/** @param {import("./markets-feed.mjs").Tick[]} ticks */
const sparkPath = (ticks) => {
  const values = ticks.map((tick) => tick.value);
  const low = Math.min(...values);
  const span = Math.max(...values) - low || 1;
  return values.map((value, index) => `${index ? "L" : "M"}${(2 + (index / Math.max(values.length - 1, 1)) * 80).toFixed(1)} ${(31 - ((value - low) / span) * 28).toFixed(1)}`).join(" ");
};

const renderTape = () => {
  const now = feed.now();
  const focused = [...el("tape").children].indexOf(/** @type {Element} */ (document.activeElement));
  el("tape").replaceChildren(...feed.symbols.map((symbol) => {
    const open = isOpen(symbol, now);
    const last = feed.last(symbol.id);
    const tile = node("button", { className: "tile" });
    tile.type = "button";
    tile.dataset.open = String(open);
    tile.setAttribute("aria-pressed", String(symbol === selected));
    tile.setAttribute("aria-label", `${symbol.name}, ${open ? `${money(last.value)} per mile` : "not tolled now"}`);
    const spark = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    spark.setAttribute("class", "tile-spark");
    spark.setAttribute("viewBox", "0 0 84 34");
    spark.setAttribute("aria-hidden", "true");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", sparkPath(feed.ticks(symbol.id).slice(-36)));
    spark.append(path);
    const session = symbol.session;
    tile.append(
      node("span", { className: "tile-code", text: symbol.code }),
      node("span", { className: "tile-state", text: open ? "Live" : "Not tolled now" }),
      node("span", { className: "tile-last", text: money(last.value) }, [node("small", { text: open ? " / mile" : " last" })]),
      spark,
      node("span", { className: "tile-delta" }, [open || !session ? deltaNode(deviation(last.value, feed.usual(symbol.id, now)), " against usual") : `Weekdays ${minuteLabel(session[0])} to ${minuteLabel(session[1])}`]),
    );
    tile.addEventListener("click", () => select(symbol));
    return tile;
  }));
  if (focused >= 0) /** @type {HTMLElement} */ (el("tape").children[focused]).focus();
};

const renderMovers = () => {
  const ranked = feed.trips()
    .map((trip) => ({ trip, change: deviation(trip.price, trip.usual) }))
    .sort((left, right) => Math.abs(right.change ?? 0) - Math.abs(left.change ?? 0))
    .slice(0, 8);
  el("mover-rows").replaceChildren(...ranked.map(({ trip, change }) => {
    const cell = node("td", { className: "deviation" });
    const bar = node("span", { className: "deviation-bar" });
    bar.style.width = `${Math.min(Math.abs(change ?? 0), 0.5) * 100}%`;
    const label = deltaNode(change, "");
    cell.dataset.direction = label.dataset.direction ?? "flat";
    cell.append(node("span", { className: "deviation-track" }, [bar]), label);
    return node("tr", {}, [
      node("td", { text: `${trip.from} → ${trip.to}` }, [node("small", { text: `${trip.symbol.code} · ${trip.miles} mi` })]),
      node("td", { className: "num", text: money(trip.price) }),
      node("td", { className: "num", text: money(trip.usual) }),
      cell,
    ]);
  }));
};

const renderHeatmap = () => {
  const grid = feed.heatmap(selected.id);
  const peak = Math.max(...grid.flat().map((value) => value ?? 0));
  const head = node("tr", {}, [node("td"), ...Array.from({ length: 8 }, (_, index) => {
    const cell = node("th", { text: hourLabel(index * 3) });
    cell.colSpan = 3;
    cell.scope = "colgroup";
    return cell;
  })]);
  const rows = HEAT_ROWS.map((day) => {
    const label = node("th", { text: WEEKDAYS[day] });
    label.scope = "row";
    return node("tr", {}, [label, ...grid[day].map((value, hour) => {
      const text = `${WEEKDAYS[day]} ${hourLabel(hour)}: ${value === null ? "not tolled" : `${money(value)} per mile`}`;
      const cell = node("td", {}, [node("span", { className: "sr-only", text })]);
      cell.title = text;
      if (value === null) cell.dataset.closed = "";
      else cell.style.setProperty("--level", String(Math.round((value / peak) * 100)));
      return cell;
    })]);
  });
  el("heatmap").replaceChildren(node("thead", {}, [head]), node("tbody", {}, rows));
  el("heat-subtitle").textContent = `${selected.code} · Average dollars per mile by hour, last 12 weeks`;
  el("scale-high").textContent = money(peak);
};

const renderStrip = () => {
  const segments = feed.segments(selected.id);
  const open = isOpen(selected, feed.now());
  const peak = Math.max(...segments.map((segment) => segment.price / segment.miles));
  const items = segments.map((segment) => {
    const item = node("li", {}, [
      node("span", { className: "strip-price", text: open ? money(segment.price) : "–" }, [node("small", { text: `${segment.miles} mi` })]),
      node("span", { className: "strip-line" }),
      node("span", { className: "strip-name", text: segment.from }),
    ]);
    item.style.setProperty("--miles", String(segment.miles));
    item.style.setProperty("--weight", open ? (segment.price / segment.miles / peak).toFixed(2) : "0");
    return item;
  });
  const end = node("li", {}, [node("span", { className: "strip-price", text: "" }), node("span", { className: "strip-line" }), node("span", { className: "strip-name", text: segments[segments.length - 1].to })]);
  end.style.setProperty("--weight", "0");
  el("strip").replaceChildren(...items, end);
  el("strip-subtitle").textContent = open ? `${selected.code} · Current toll for each stretch, in travel order` : `${selected.code} · Not tolled right now`;
};

const renderPipeline = () => {
  const health = feed.health();
  /** @type {[string, string][]} */
  const facts = [
    ["Source", "Simulated feed"],
    ["Last poll", dayTime.format(health.lastTick * 1000)],
    ["Polls today", String(health.polls)],
    ["Backfilled today", String(health.backfilled)],
    ["Load delay", `${health.lagSeconds} s`],
    ["History", "12 weeks"],
  ];
  el("pipeline").replaceChildren(...facts.map(([term, value]) => node("div", {}, [node("dt", { text: term }), node("dd", { text: value })])));
  el("clock").textContent = `Simulated clock ${dayTime.format(feed.now() * 1000)}`;
};

const renderLive = () => {
  renderTape();
  renderMovers();
  renderStrip();
  renderPipeline();
};

/** @param {MarketSymbol} symbol */
const select = (symbol) => {
  selected = symbol;
  renderChart();
  renderHeatmap();
  renderLive();
};

for (const button of /** @type {NodeListOf<HTMLButtonElement>} */ (el("intervals").querySelectorAll("button"))) {
  button.addEventListener("click", () => {
    interval = Number(button.dataset.interval);
    for (const other of el("intervals").querySelectorAll("button")) other.setAttribute("aria-pressed", String(other === button));
    renderChart();
  });
}

const pause = el("pause");
const showPaused = () => {
  pause.setAttribute("aria-pressed", String(paused));
  pause.textContent = paused ? "Resume feed" : "Pause feed";
};
pause.addEventListener("click", () => {
  paused = !paused;
  showPaused();
});

const shell = /** @type {HTMLElement} */ (document.querySelector(".market-shell"));
const dockToggle = el("dock-toggle");
dockToggle.addEventListener("click", () => {
  const closed = shell.dataset.dock !== "closed";
  shell.dataset.dock = closed ? "closed" : "open";
  dockToggle.setAttribute("aria-expanded", String(!closed));
  dockToggle.textContent = closed ? "Ask TollChat" : "Hide";
});

el("replay-rate").textContent = String(STEP_MS / 1000);
showPaused();
select(selected);
setInterval(() => {
  if (paused) return;
  if (feed.step().includes(selected.id)) updateChart();
  renderLive();
}, STEP_MS);
