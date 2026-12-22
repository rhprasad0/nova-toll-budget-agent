/**
 * The markets.json document the page renders. v2/markets/contract.py builds and validates it.
 * Candles, averages, usual prices, movers and stretches all arrive computed.
 *
 * @typedef {"usd_per_mile" | "usd_longest_trip"} Unit
 * @typedef {"i95-nb" | "i95-sb" | "i66-eb" | "i66-wb"} SymbolId
 * @typedef {{ time: number, open: number, high: number, low: number, close: number, average: number | null, usual: number | null }} Candle
 * @typedef {{ m30: Candle[], h1: Candle[], d1: Candle[] }} Candles
 * @typedef {"m30" | "h1" | "d1"} CandleLength
 * @typedef {{ days: "weekdays", start: string, end: string }} TolledHours
 * @typedef {{ time: number, value: number }} LastPrice
 * @typedef {{ from: string, to: string, price: number }} Stretch
 * @typedef {{
 *   id: SymbolId, code: string, name: string, corridor: "i95" | "i66", priced_now: boolean,
 *   tolled_hours: TolledHours | null, last: LastPrice | null, usual_now: number | null,
 *   candles: Candles, heatmap: (number | null)[][], stretches: Stretch[],
 * }} MarketSymbol
 * @typedef {{ symbol: SymbolId, from: string, to: string, price: number, usual: number | null, distance_miles: number | null }} Mover
 * @typedef {{
 *   last_poll_at: string | null, polls_received_today: number, polls_expected_today: number,
 *   ingest_delay_seconds: number | null, history_days: number,
 * }} Pipeline
 * @typedef {{
 *   schema_version: 1, generated_at: string, simulated: boolean, unit: Unit,
 *   symbols: MarketSymbol[], movers: Mover[], pipeline: Pipeline,
 * }} Snapshot
 */

export {};
