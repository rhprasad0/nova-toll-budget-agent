/**
 * @typedef {{ time: number, value: number }} Tick
 * @typedef {{ name: string, miles: number }} Zone
 * @typedef {{
 *   id: string, code: string, name: string, corridor: "i95" | "i66", tickSeconds: number,
 *   session: [number, number] | null, floor: number, peak: number, peakMinute: number, peakWidth: number,
 *   shoulder: number, shoulderMinute: number, weekend: number, zones: Zone[], trips: [number, number][],
 * }} MarketSymbol
 * @typedef {{ id: string, symbol: MarketSymbol, from: string, to: string, miles: number, price: number, usual: number | null }} TripQuote
 * @typedef {{ from: string, to: string, miles: number, price: number }} SegmentQuote
 */

const DAY = 86400;
const HISTORY_DAYS = 84;
const SLOT_SECONDS = 1800;
const SLOTS_PER_DAY = DAY / SLOT_SECONDS;
export const SIMULATION_START = Date.UTC(2026, 11, 15, 7, 30) / 1000;

const I95_ZONES = [
  { name: "Garrisonville Rd", miles: 5 },
  { name: "Quantico", miles: 4 },
  { name: "Dumfries Rd", miles: 6 },
  { name: "Prince William Pkwy", miles: 6 },
  { name: "Lorton", miles: 5 },
  { name: "Springfield", miles: 4 },
  { name: "Edsall Rd", miles: 6 },
  { name: "Pentagon", miles: 0 },
];
const I66_ZONES = [
  { name: "I-495", miles: 1.5 },
  { name: "Route 7", miles: 1.5 },
  { name: "Westmoreland St", miles: 2 },
  { name: "Fairfax Dr", miles: 2.5 },
  { name: "Spout Run", miles: 1.5 },
  { name: "Rosslyn", miles: 0 },
];

/** @param {Zone[]} zones */
const reversed = (zones) => zones.map((zone, index) => ({ name: zones[zones.length - 1 - index].name, miles: index < zones.length - 1 ? zones[zones.length - 2 - index].miles : 0 }));

/** @type {MarketSymbol[]} */
export const SYMBOLS = [
  { id: "i95-nb", code: "I95·NB", name: "I-95 / I-395 Express, northbound", corridor: "i95", tickSeconds: 300, session: null, floor: 0.16, peak: 0.92, peakMinute: 450, peakWidth: 75, shoulder: 0.14, shoulderMinute: 1020, weekend: 0.3, zones: I95_ZONES, trips: [[0, 7], [2, 7], [3, 5], [5, 7]] },
  { id: "i95-sb", code: "I95·SB", name: "I-95 / I-395 Express, southbound", corridor: "i95", tickSeconds: 300, session: null, floor: 0.16, peak: 0.84, peakMinute: 1020, peakWidth: 85, shoulder: 0.1, shoulderMinute: 450, weekend: 0.34, zones: reversed(I95_ZONES), trips: [[0, 7], [0, 5], [2, 4], [0, 2]] },
  { id: "i66-eb", code: "I66·EB", name: "I-66 Inside the Beltway, eastbound", corridor: "i66", tickSeconds: 360, session: [330, 570], floor: 0.35, peak: 1.3, peakMinute: 465, peakWidth: 55, shoulder: 0, shoulderMinute: 0, weekend: 0, zones: I66_ZONES, trips: [[0, 5], [1, 5], [0, 3], [3, 5]] },
  { id: "i66-wb", code: "I66·WB", name: "I-66 Inside the Beltway, westbound", corridor: "i66", tickSeconds: 360, session: [900, 1140], floor: 0.3, peak: 1.02, peakMinute: 1030, peakWidth: 60, shoulder: 0, shoulderMinute: 0, weekend: 0, zones: reversed(I66_ZONES), trips: [[0, 5], [0, 4], [2, 5], [0, 2]] },
];

const WEEKDAY_FACTOR = [0, 0.92, 1.04, 1.08, 1.02, 0.78, 0];

/** @param {number} seed */
const random = (seed) => () => {
  seed = (seed + 0x6d2b79f5) | 0;
  let value = Math.imul(seed ^ (seed >>> 15), 1 | seed);
  value = (value + Math.imul(value ^ (value >>> 7), 61 | value)) ^ value;
  return ((value ^ (value >>> 14)) >>> 0) / 4294967296;
};

/** @param {number} x @param {number} center @param {number} width */
const bell = (x, center, width) => Math.exp(-(((x - center) / width) ** 2) / 2);
/** @param {number} time */
const weekday = (time) => new Date(time * 1000).getUTCDay();
/** @param {number} time */
const minuteOfDay = (time) => (((time % DAY) + DAY) % DAY) / 60;
/** @param {number} time */
const slotKey = (time) => weekday(time) * SLOTS_PER_DAY + Math.floor((((time % DAY) + DAY) % DAY) / SLOT_SECONDS);

/** @param {MarketSymbol} symbol @param {number} time */
export const isOpen = (symbol, time) => {
  if (!symbol.session) return true;
  const day = weekday(time);
  const minute = minuteOfDay(time);
  return day > 0 && day < 6 && minute >= symbol.session[0] && minute < symbol.session[1];
};

/** @param {MarketSymbol} symbol @param {number} time */
const level = (symbol, time) => {
  const minute = minuteOfDay(time);
  const factor = WEEKDAY_FACTOR[weekday(time)];
  if (!factor) return symbol.floor + symbol.weekend * bell(minute, 810, 170);
  return symbol.floor + factor * (symbol.peak * bell(minute, symbol.peakMinute, symbol.peakWidth) + symbol.shoulder * bell(minute, symbol.shoulderMinute, 110));
};

/** @param {number} index @param {number} time */
const segmentFactor = (index, time) => 1 + 0.22 * Math.sin(time / 5400 + index * 1.7);

export const createFeed = () => {
  let clock = SIMULATION_START;
  const markets = SYMBOLS.map((symbol, index) => {
    const next = random(index * 7919 + 17);
    const normal = () => next() + next() + next() + next() - 2;
    let drift = 0;
    let shock = 0;
    /** @param {number} time @returns {Tick} */
    const tick = (time) => {
      drift = 0.86 * drift + 0.07 * normal();
      shock = next() < 0.004 && weekday(time) % 6 ? 0.35 + 0.5 * next() : shock * 0.88;
      return { time, value: Math.max(0.05, Math.round(level(symbol, time) * (1 + drift + shock) * 100) / 100) };
    };
    /** @type {Tick[]} */
    const ticks = [];
    const sums = new Float64Array(7 * SLOTS_PER_DAY);
    const counts = new Uint32Array(7 * SLOTS_PER_DAY);
    for (let time = SIMULATION_START - HISTORY_DAYS * DAY; time <= SIMULATION_START; time += symbol.tickSeconds) {
      if (!isOpen(symbol, time)) continue;
      const made = tick(time);
      ticks.push(made);
      sums[slotKey(time)] += made.value;
      counts[slotKey(time)] += 1;
    }
    return { symbol, ticks, tick, sums, counts };
  });
  const byId = new Map(markets.map((market) => [market.symbol.id, market]));
  /** @param {string} id */
  const market = (id) => /** @type {(typeof markets)[number]} */ (byId.get(id));

  /** @param {string} id @param {number} time */
  const usual = (id, time) => {
    const { sums, counts } = market(id);
    const key = slotKey(time);
    return counts[key] ? sums[key] / counts[key] : null;
  };
  /** @param {string} id */
  const last = (id) => {
    const { ticks } = market(id);
    return ticks[ticks.length - 1];
  };

  return {
    symbols: SYMBOLS,
    now: () => clock,
    /** @param {string} id */
    ticks: (id) => market(id).ticks,
    usual,
    last,
    /** @returns {string[]} */
    step: () => {
      const due = Math.min(...markets.map(({ symbol }) => (Math.floor(clock / symbol.tickSeconds) + 1) * symbol.tickSeconds));
      clock = due;
      const changed = [];
      for (const { symbol, ticks, tick } of markets) {
        if (due % symbol.tickSeconds || !isOpen(symbol, due)) continue;
        ticks.push(tick(due));
        changed.push(symbol.id);
      }
      return changed;
    },
    /** @param {string} id @returns {SegmentQuote[]} */
    segments: (id) => {
      const { symbol } = market(id);
      const { value } = last(id);
      return symbol.zones.slice(0, -1).map((zone, index) => ({ from: zone.name, to: symbol.zones[index + 1].name, miles: zone.miles, price: Math.round(value * zone.miles * segmentFactor(index, clock) * 20) / 20 }));
    },
    /** @returns {TripQuote[]} */
    trips: () => markets.filter(({ symbol }) => isOpen(symbol, clock)).flatMap(({ symbol }) => {
      const { value } = last(symbol.id);
      const expected = usual(symbol.id, clock);
      return symbol.trips.map(([from, to]) => {
        let miles = 0;
        let price = 0;
        for (let index = from; index < to; index += 1) {
          miles += symbol.zones[index].miles;
          price += value * symbol.zones[index].miles * segmentFactor(index, clock);
        }
        return { id: `${symbol.id}:${from}:${to}`, symbol, from: symbol.zones[from].name, to: symbol.zones[to].name, miles, price: Math.round(price * 20) / 20, usual: expected === null ? null : Math.round(expected * miles * 20) / 20 };
      });
    }),
    /** @param {string} id */
    heatmap: (id) => {
      const { sums, counts } = market(id);
      return Array.from({ length: 7 }, (_, day) => Array.from({ length: 24 }, (_, hour) => {
        const key = day * SLOTS_PER_DAY + hour * 2;
        const count = counts[key] + counts[key + 1];
        return count ? (sums[key] + sums[key + 1]) / count : null;
      }));
    },
    health: () => {
      const midnight = Math.floor(clock / DAY) * DAY;
      const polls = markets.reduce((total, { ticks }) => {
        let count = 0;
        for (let index = ticks.length - 1; index >= 0 && ticks[index].time >= midnight; index -= 1) count += 1;
        return total + count;
      }, 0);
      return { polls, backfilled: 2, lagSeconds: 3 + (Math.floor(clock / 300) % 5), lastTick: Math.max(...markets.map(({ ticks }) => ticks[ticks.length - 1].time)) };
    },
  };
};
