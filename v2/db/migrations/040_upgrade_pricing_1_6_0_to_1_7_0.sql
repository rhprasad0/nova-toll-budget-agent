\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = pg_catalog, pg_temp;
SET LOCAL lock_timeout = '5s';
SELECT pg_advisory_xact_lock(hashtext('tollchat-v2-pricing-schema-version'));
DO $migration$
DECLARE current_version text;
BEGIN
    SELECT version INTO STRICT current_version FROM pricing.schema_version WHERE singleton;
    IF current_version NOT IN ('1.6.0', '1.7.0') THEN
        RAISE EXCEPTION 'expected pricing 1.6.0 or 1.7.0, got %', current_version;
    END IF;
END
$migration$;
DROP VIEW IF EXISTS pricing.markets_pipeline;
DROP VIEW IF EXISTS pricing.markets_stretches;
DROP VIEW IF EXISTS pricing.markets_top_movers;
DROP VIEW IF EXISTS pricing.markets_candles_1d;
DROP VIEW IF EXISTS pricing.markets_candles_1h;
DROP VIEW IF EXISTS pricing.markets_candles_30m;
DROP VIEW IF EXISTS pricing.markets_heatmap;
DROP VIEW IF EXISTS pricing.markets_usual_slots;
DROP VIEW IF EXISTS pricing.markets_usual_ticks;
DROP VIEW IF EXISTS pricing.markets_ticks;
DROP VIEW IF EXISTS pricing.markets_trip_quotes;
CREATE OR REPLACE FUNCTION pricing.markets_clock() RETURNS timestamptz
LANGUAGE sql
STABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(
        nullif(current_setting('pricing.markets_clock', true), '')::timestamptz,
        statement_timestamp()
    )
$$;

CREATE OR REPLACE VIEW pricing.markets_trip_quotes AS
SELECT
    symbol,
    interval_end_at,
    start_zone_id,
    end_zone_id,
    max(start_zone_name) AS start_zone_name,
    max(end_zone_name) AS end_zone_name,
    max(zone_toll_rate_usd) AS toll_usd,
    min(ingested_at) AS ingested_at,
    min(priced_at) AS priced_at
FROM (
    SELECT
        CASE corridor_name WHEN 'I-95-NB' THEN 'i95-nb' ELSE 'i95-sb' END AS symbol,
        interval_end_at,
        start_zone_id,
        end_zone_id,
        start_zone_name,
        end_zone_name,
        zone_toll_rate_usd,
        ingested_at,
        interval_end_at - interval '5 minutes' AS priced_at
    FROM pricing.trip_pricing_i95
    WHERE interval_end_at > pricing.markets_clock() - interval '400 days'
      AND interval_end_at <= pricing.markets_clock()
      AND (
          (corridor_name = 'I-95-NB' AND link_status = 'NORTHBOUND_OPEN')
          OR (corridor_name = 'I-95-SB' AND link_status = 'SOUTHBOUND_OPEN')
      )
    UNION ALL
    SELECT
        CASE WHEN start_zone_id BETWEEN 3100 AND 3199 THEN 'i66-eb' ELSE 'i66-wb' END,
        interval_end_at,
        start_zone_id,
        end_zone_id,
        start_zone_name,
        end_zone_name,
        zone_toll_rate_usd,
        ingested_at,
        interval_start_at
    FROM pricing.trip_pricing_i66
    WHERE interval_end_at > pricing.markets_clock() - interval '400 days'
      AND interval_end_at <= pricing.markets_clock()
      AND extract(isodow FROM interval_start_at AT TIME ZONE 'America/New_York') <= 5
      AND (
          (
              start_zone_id BETWEEN 3100 AND 3199
              AND end_zone_id BETWEEN 3100 AND 3199
              AND (interval_start_at AT TIME ZONE 'America/New_York')::time >= time '05:30'
              AND (interval_start_at AT TIME ZONE 'America/New_York')::time < time '09:30'
          )
          OR (
              start_zone_id BETWEEN 3200 AND 3299
              AND end_zone_id BETWEEN 3200 AND 3299
              AND (interval_start_at AT TIME ZONE 'America/New_York')::time >= time '15:00'
              AND (interval_start_at AT TIME ZONE 'America/New_York')::time < time '19:00'
          )
      )
) AS feed
GROUP BY symbol, interval_end_at, start_zone_id, end_zone_id;

CREATE OR REPLACE VIEW pricing.markets_ticks AS
SELECT
    symbol,
    interval_end_at,
    min(priced_at) AS priced_at,
    min(priced_at) AT TIME ZONE 'America/New_York' AS local_at,
    max(zone_toll_rate_usd) AS value
FROM (
    SELECT
        CASE od_pair_id WHEN 1279 THEN 'i95-nb' ELSE 'i95-sb' END AS symbol,
        interval_end_at,
        interval_end_at - interval '5 minutes' AS priced_at,
        zone_toll_rate_usd
    FROM pricing.trip_pricing_i95
    WHERE od_pair_id IN (1279, 1289)
      AND interval_end_at > pricing.markets_clock() - interval '400 days'
      AND interval_end_at <= pricing.markets_clock()
      AND (
          (od_pair_id = 1279 AND corridor_name = 'I-95-NB' AND link_status = 'NORTHBOUND_OPEN')
          OR (od_pair_id = 1289 AND corridor_name = 'I-95-SB' AND link_status = 'SOUTHBOUND_OPEN')
      )
    UNION ALL
    SELECT
        CASE start_zone_id WHEN 3100 THEN 'i66-eb' ELSE 'i66-wb' END,
        interval_end_at,
        interval_start_at,
        zone_toll_rate_usd
    FROM pricing.trip_pricing_i66
    WHERE (start_zone_id, end_zone_id) IN ((3100, 3130), (3200, 3230))
      AND interval_end_at > pricing.markets_clock() - interval '400 days'
      AND interval_end_at <= pricing.markets_clock()
      AND extract(isodow FROM interval_start_at AT TIME ZONE 'America/New_York') <= 5
      AND (
          (
              start_zone_id = 3100
              AND (interval_start_at AT TIME ZONE 'America/New_York')::time >= time '05:30'
              AND (interval_start_at AT TIME ZONE 'America/New_York')::time < time '09:30'
          )
          OR (
              start_zone_id = 3200
              AND (interval_start_at AT TIME ZONE 'America/New_York')::time >= time '15:00'
              AND (interval_start_at AT TIME ZONE 'America/New_York')::time < time '19:00'
          )
      )
) AS benchmark
GROUP BY symbol, interval_end_at;

CREATE OR REPLACE VIEW pricing.markets_usual_ticks AS
SELECT
    symbol,
    interval_end_at,
    (local_at)::date AS local_date,
    extract(isodow FROM local_at)::integer AS isodow,
    extract(hour FROM local_at)::integer AS hour,
    extract(hour FROM local_at)::integer * 2 + extract(minute FROM local_at)::integer / 30 AS slot,
    value
FROM pricing.markets_ticks
WHERE interval_end_at > pricing.markets_clock() - interval '86 days'
  AND (local_at)::date >= (pricing.markets_clock() AT TIME ZONE 'America/New_York')::date - 84
  AND (local_at)::date < (pricing.markets_clock() AT TIME ZONE 'America/New_York')::date;

CREATE OR REPLACE VIEW pricing.markets_usual_slots AS
SELECT
    symbol,
    isodow,
    slot,
    count(DISTINCT local_date)::integer AS days,
    CASE WHEN count(DISTINCT local_date) >= 3 THEN avg(value) END AS usual
FROM pricing.markets_usual_ticks
GROUP BY symbol, isodow, slot;

CREATE OR REPLACE VIEW pricing.markets_heatmap AS
SELECT
    symbol,
    isodow,
    hour,
    count(DISTINCT local_date)::integer AS days,
    avg(value) AS mean
FROM pricing.markets_usual_ticks
GROUP BY symbol, isodow, hour;

CREATE OR REPLACE VIEW pricing.markets_candles_30m AS
SELECT
    candle.symbol,
    candle.bucket_at,
    candle.open,
    candle.high,
    candle.low,
    candle.close,
    candle.average_close,
    usual.usual
FROM (
    SELECT
        bucket.*,
        CASE WHEN count(*) OVER recent = 20 THEN avg(close) OVER recent END AS average_close
    FROM (
        SELECT
            symbol,
            date_bin('30 minutes', priced_at, timestamptz '2000-01-01 00:00:00+00') AS bucket_at,
            (array_agg(value ORDER BY priced_at))[1] AS open,
            max(value) AS high,
            min(value) AS low,
            (array_agg(value ORDER BY priced_at DESC))[1] AS close
        FROM pricing.markets_ticks
        WHERE interval_end_at > pricing.markets_clock() - interval '21 days'
        GROUP BY symbol, date_bin('30 minutes', priced_at, timestamptz '2000-01-01 00:00:00+00')
    ) AS bucket
    WINDOW recent AS (
        PARTITION BY symbol ORDER BY bucket_at ROWS BETWEEN 19 PRECEDING AND CURRENT ROW
    )
) AS candle
LEFT JOIN pricing.markets_usual_slots AS usual
  ON usual.symbol = candle.symbol
 AND usual.isodow = extract(isodow FROM candle.bucket_at AT TIME ZONE 'America/New_York')::integer
 AND usual.slot = extract(hour FROM candle.bucket_at AT TIME ZONE 'America/New_York')::integer * 2
     + extract(minute FROM candle.bucket_at AT TIME ZONE 'America/New_York')::integer / 30
WHERE candle.bucket_at >= date_bin(
    '30 minutes',
    pricing.markets_clock() - interval '14 days',
    timestamptz '2000-01-01 00:00:00+00'
);

CREATE OR REPLACE VIEW pricing.markets_candles_1h AS
SELECT
    candle.symbol,
    candle.bucket_at,
    candle.open,
    candle.high,
    candle.low,
    candle.close,
    candle.average_close,
    CASE WHEN heat.days >= 3 THEN heat.mean END AS usual
FROM (
    SELECT
        bucket.*,
        CASE WHEN count(*) OVER recent = 20 THEN avg(close) OVER recent END AS average_close
    FROM (
        SELECT
            symbol,
            date_bin('1 hour', priced_at, timestamptz '2000-01-01 00:00:00+00') AS bucket_at,
            (array_agg(value ORDER BY priced_at))[1] AS open,
            max(value) AS high,
            min(value) AS low,
            (array_agg(value ORDER BY priced_at DESC))[1] AS close
        FROM pricing.markets_ticks
        WHERE interval_end_at > pricing.markets_clock() - interval '70 days'
        GROUP BY symbol, date_bin('1 hour', priced_at, timestamptz '2000-01-01 00:00:00+00')
    ) AS bucket
    WINDOW recent AS (
        PARTITION BY symbol ORDER BY bucket_at ROWS BETWEEN 19 PRECEDING AND CURRENT ROW
    )
) AS candle
LEFT JOIN pricing.markets_heatmap AS heat
  ON heat.symbol = candle.symbol
 AND heat.isodow = extract(isodow FROM candle.bucket_at AT TIME ZONE 'America/New_York')::integer
 AND heat.hour = extract(hour FROM candle.bucket_at AT TIME ZONE 'America/New_York')::integer
WHERE candle.bucket_at >= date_bin(
    '1 hour',
    pricing.markets_clock() - interval '60 days',
    timestamptz '2000-01-01 00:00:00+00'
);

CREATE OR REPLACE VIEW pricing.markets_candles_1d AS
SELECT
    candle.symbol,
    candle.bucket_at,
    candle.open,
    candle.high,
    candle.low,
    candle.close,
    candle.average_close,
    NULL::numeric AS usual
FROM (
    SELECT
        bucket.*,
        CASE WHEN count(*) OVER recent = 20 THEN avg(close) OVER recent END AS average_close
    FROM (
        SELECT
            symbol,
            date_trunc('day', priced_at, 'America/New_York') AS bucket_at,
            (array_agg(value ORDER BY priced_at))[1] AS open,
            max(value) AS high,
            min(value) AS low,
            (array_agg(value ORDER BY priced_at DESC))[1] AS close
        FROM pricing.markets_ticks
        GROUP BY symbol, date_trunc('day', priced_at, 'America/New_York')
    ) AS bucket
    WINDOW recent AS (
        PARTITION BY symbol ORDER BY bucket_at ROWS BETWEEN 19 PRECEDING AND CURRENT ROW
    )
) AS candle
WHERE candle.bucket_at >= date_trunc(
    'day', pricing.markets_clock() - interval '365 days', 'America/New_York'
);

CREATE OR REPLACE VIEW pricing.markets_top_movers AS
WITH latest AS (
    SELECT symbol, max(interval_end_at) AS interval_end_at
    FROM pricing.markets_trip_quotes
    WHERE interval_end_at > pricing.markets_clock() - interval '1 hour'
    GROUP BY symbol
), current_trips AS (
    SELECT quote.*
    FROM pricing.markets_trip_quotes AS quote
    JOIN latest USING (symbol, interval_end_at)
    WHERE quote.interval_end_at > pricing.markets_clock() - interval '1 hour'
      AND quote.start_zone_id <> quote.end_zone_id
), slots AS (
    SELECT
        symbol,
        (
            date_bin('30 minutes', min(priced_at) AT TIME ZONE 'America/New_York', timestamp '2000-01-01')
            - make_interval(weeks => week)
        ) AT TIME ZONE 'America/New_York' AS slot_at
    FROM current_trips, generate_series(1, 12) AS week
    GROUP BY symbol, week
), history AS (
    SELECT
        slots.symbol,
        past.start_zone_id,
        past.end_zone_id,
        count(*)::integer AS days,
        sum(past.total_usd) / sum(past.quotes) AS mean
    FROM slots
    CROSS JOIN LATERAL (
        SELECT
            quote.start_zone_id,
            quote.end_zone_id,
            sum(quote.toll_usd) AS total_usd,
            count(*) AS quotes
        FROM pricing.markets_trip_quotes AS quote
        WHERE quote.symbol = slots.symbol
          AND quote.interval_end_at > slots.slot_at
          AND quote.interval_end_at <= slots.slot_at + interval '36 minutes'
          AND quote.priced_at >= slots.slot_at
          AND quote.priced_at < slots.slot_at + interval '30 minutes'
        GROUP BY quote.start_zone_id, quote.end_zone_id
    ) AS past
    GROUP BY slots.symbol, past.start_zone_id, past.end_zone_id
)
SELECT
    trip.symbol,
    trip.interval_end_at,
    trip.start_zone_id,
    trip.start_zone_name,
    trip.end_zone_id,
    trip.end_zone_name,
    trip.toll_usd AS current_usd,
    CASE WHEN history.days >= 3 THEN history.mean END AS usual_usd
FROM current_trips AS trip
LEFT JOIN history
  ON history.symbol = trip.symbol
 AND history.start_zone_id = trip.start_zone_id
 AND history.end_zone_id = trip.end_zone_id;

CREATE OR REPLACE VIEW pricing.markets_stretches AS
WITH latest AS (
    SELECT symbol, max(interval_end_at) AS interval_end_at
    FROM pricing.markets_trip_quotes
    WHERE interval_end_at > pricing.markets_clock() - interval '1 hour'
    GROUP BY symbol
), current_trips AS (
    SELECT quote.*
    FROM pricing.markets_trip_quotes AS quote
    JOIN latest USING (symbol, interval_end_at)
    WHERE quote.interval_end_at > pricing.markets_clock() - interval '1 hour'
      AND quote.start_zone_id <> quote.end_zone_id
), upstream AS (
    SELECT symbol, end_zone_id AS zone_id, count(*)::integer AS zones_before
    FROM current_trips
    GROUP BY symbol, end_zone_id
)
SELECT
    trip.symbol,
    trip.interval_end_at,
    coalesce(origin.zones_before, 0) AS position,
    trip.start_zone_name,
    trip.end_zone_name,
    trip.toll_usd
FROM current_trips AS trip
LEFT JOIN upstream AS origin
  ON origin.symbol = trip.symbol AND origin.zone_id = trip.start_zone_id
JOIN upstream AS finish
  ON finish.symbol = trip.symbol
 AND finish.zone_id = trip.end_zone_id
 AND finish.zones_before = coalesce(origin.zones_before, 0) + 1;

CREATE OR REPLACE VIEW pricing.markets_pipeline AS
WITH clock AS (
    SELECT
        pricing.markets_clock() AS now_at,
        date_trunc('day', pricing.markets_clock(), 'America/New_York') AS today_at
), polls AS (
    SELECT 'i95'::text AS feed, interval_end_at, min(ingested_at) AS ingested_at
    FROM pricing.trip_pricing_i95, clock
    WHERE interval_end_at > clock.today_at
      AND interval_end_at <= clock.now_at
      AND corridor_name IN ('I-95-NB', 'I-95-SB')
    GROUP BY interval_end_at
    UNION ALL
    SELECT 'i66', interval_end_at, min(ingested_at)
    FROM pricing.markets_trip_quotes
    WHERE interval_end_at > date_trunc('day', pricing.markets_clock(), 'America/New_York')
      AND symbol IN ('i66-eb', 'i66-wb')
      AND priced_at >= date_trunc('day', pricing.markets_clock(), 'America/New_York')
    GROUP BY interval_end_at
), expected AS (
    SELECT
        (
            SELECT count(*)
            FROM clock, generate_series(
                clock.today_at + interval '10 minutes', clock.now_at, interval '10 minutes'
            ) AS poll(end_at)
        ) + (
            SELECT count(*)
            FROM clock, generate_series(
                clock.today_at, clock.now_at - interval '6 minutes', interval '6 minutes'
            ) AS poll(start_at)
            WHERE extract(isodow FROM poll.start_at AT TIME ZONE 'America/New_York') <= 5
              AND (
                  (
                      (poll.start_at AT TIME ZONE 'America/New_York')::time >= time '05:30'
                      AND (poll.start_at AT TIME ZONE 'America/New_York')::time < time '09:30'
                  )
                  OR (
                      (poll.start_at AT TIME ZONE 'America/New_York')::time >= time '15:00'
                      AND (poll.start_at AT TIME ZONE 'America/New_York')::time < time '19:00'
                  )
              )
        ) AS polls_expected
), history AS (
    SELECT
        greatest(
            (SELECT max(interval_end_at) FROM pricing.trip_pricing_i95
             WHERE interval_end_at <= pricing.markets_clock()),
            (SELECT max(interval_end_at) FROM pricing.trip_pricing_i66
             WHERE interval_end_at <= pricing.markets_clock())
        ) AS last_interval_end_at,
        least(
            (SELECT min(interval_end_at) FROM pricing.trip_pricing_i95
             WHERE interval_end_at > pricing.markets_clock() - interval '365 days'),
            (SELECT min(interval_end_at) FROM pricing.trip_pricing_i66
             WHERE interval_end_at > pricing.markets_clock() - interval '365 days')
        ) AS first_interval_end_at
)
SELECT
    history.last_interval_end_at,
    history.first_interval_end_at,
    (SELECT count(*) FROM polls)::integer AS polls_received_today,
    expected.polls_expected::integer AS polls_expected_today,
    (
        SELECT percentile_cont(0.5) WITHIN GROUP (
            ORDER BY extract(epoch FROM polls.ingested_at - polls.interval_end_at)
        )
        FROM polls
    ) AS median_ingest_delay_seconds
FROM history, expected;
DO $migration$
BEGIN
    IF to_regrole('pricing_reader') IS NOT NULL THEN
        GRANT SELECT ON
            pricing.markets_trip_quotes,
            pricing.markets_ticks,
            pricing.markets_usual_ticks,
            pricing.markets_usual_slots,
            pricing.markets_heatmap,
            pricing.markets_candles_30m,
            pricing.markets_candles_1h,
            pricing.markets_candles_1d,
            pricing.markets_top_movers,
            pricing.markets_stretches,
            pricing.markets_pipeline
        TO pricing_reader;
    END IF;
END
$migration$;
UPDATE pricing.schema_version SET version = '1.7.0', installed_at = now()
WHERE singleton AND version = '1.6.0';
COMMIT;
