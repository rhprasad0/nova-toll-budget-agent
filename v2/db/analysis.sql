-- Shared dynamic-pricing analysis surfaces. Included by the blank bootstrap
-- and the additive online migration after the raw tables/current views exist.

CREATE OR REPLACE VIEW pricing.current_i95_direction AS
WITH sources AS (
    SELECT
        max(corridor_name) FILTER (WHERE od_pair_id = 1132) AS northbound_corridor_name,
        max(link_status) FILTER (WHERE od_pair_id = 1132) AS northbound_link_status,
        max(interval_end_at) FILTER (WHERE od_pair_id = 1132) AS northbound_interval_end_at,
        max(calculated_at) FILTER (WHERE od_pair_id = 1132) AS northbound_calculated_at,
        max(corridor_name) FILTER (WHERE od_pair_id = 1151) AS southbound_corridor_name,
        max(link_status) FILTER (WHERE od_pair_id = 1151) AS southbound_link_status,
        max(interval_end_at) FILTER (WHERE od_pair_id = 1151) AS southbound_interval_end_at,
        max(calculated_at) FILTER (WHERE od_pair_id = 1151) AS southbound_calculated_at
    FROM pricing.current_trip_pricing_i95
    WHERE od_pair_id IN (1132, 1151)
), classified AS (
    SELECT
        sources.*,
        CASE
            WHEN northbound_interval_end_at IS NULL OR southbound_interval_end_at IS NULL
                THEN 'missing_source'
            WHEN northbound_corridor_name <> 'I-95-NB' OR southbound_corridor_name <> 'I-95-SB'
                THEN 'invalid_source'
            WHEN northbound_interval_end_at <> southbound_interval_end_at
                THEN 'interval_mismatch'
            WHEN (northbound_link_status = 'NORTHBOUND_OPEN')
              <> (southbound_link_status = 'SOUTHBOUND_OPEN')
                THEN 'available'
            ELSE 'indeterminate'
        END AS direction_state
    FROM sources
)
SELECT
    CASE
        WHEN direction_state = 'available' AND northbound_link_status = 'NORTHBOUND_OPEN'
            THEN 'Northbound'
        WHEN direction_state = 'available' THEN 'Southbound'
    END AS direction,
    direction_state,
    CASE WHEN direction_state = 'available' THEN northbound_interval_end_at END AS interval_end_at,
    northbound_corridor_name,
    northbound_link_status,
    northbound_interval_end_at,
    northbound_calculated_at,
    southbound_corridor_name,
    southbound_link_status,
    southbound_interval_end_at,
    southbound_calculated_at
FROM classified;

CREATE OR REPLACE VIEW pricing.i95_modeled_od_proxy AS
SELECT *
FROM (
    VALUES
        (1374, 1146, 'NORTHBOUND_OPEN'),
        (1375, 1263, 'NORTHBOUND_OPEN'),
        (1376, 1264, 'NORTHBOUND_OPEN'),
        (1377, 1265, 'NORTHBOUND_OPEN'),
        (1378, 1158, 'SOUTHBOUND_OPEN'),
        (1379, 1159, 'SOUTHBOUND_OPEN'),
        (1380, 1160, 'SOUTHBOUND_OPEN'),
        (1381, 1161, 'SOUTHBOUND_OPEN'),
        (1382, 1162, 'SOUTHBOUND_OPEN'),
        (1383, 1163, 'SOUTHBOUND_OPEN'),
        (1384, 1164, 'SOUTHBOUND_OPEN'),
        (1385, 1165, 'SOUTHBOUND_OPEN'),
        (1386, 1166, 'SOUTHBOUND_OPEN'),
        (1387, 1167, 'SOUTHBOUND_OPEN'),
        (1388, 1288, 'SOUTHBOUND_OPEN'),
        (1389, 1315, 'SOUTHBOUND_OPEN')
) AS proxy (target_od_pair_id, proxy_od_pair_id, required_status);

CREATE OR REPLACE VIEW pricing.modeled_trip_pricing_i95 AS
SELECT
    p.target_od_pair_id AS od_pair_id,
    v.corridor_name,
    CASE WHEN v.link_status = p.required_status THEN v.zone_toll_rate_usd END AS zone_toll_rate_usd,
    v.interval_end_at,
    v.calculated_at,
    v.link_status,
    p.proxy_od_pair_id,
    true AS modeled,
    'identity_proxy_v1'::text AS pricing_method,
    v.start_zone_id,
    v.end_zone_id
FROM pricing.i95_modeled_od_proxy p
JOIN pricing.trip_pricing_i95 v ON v.od_pair_id = p.proxy_od_pair_id;

CREATE OR REPLACE VIEW pricing.modeled_current_trip_pricing_i95 AS
SELECT
    p.target_od_pair_id AS od_pair_id,
    v.corridor_name,
    v.zone_toll_rate_usd,
    v.interval_end_at,
    v.calculated_at,
    v.link_status,
    p.proxy_od_pair_id,
    true AS modeled,
    'identity_proxy_v1'::text AS pricing_method
FROM pricing.i95_modeled_od_proxy p
JOIN pricing.current_trip_pricing_i95 v
  ON v.od_pair_id = p.proxy_od_pair_id
 AND v.link_status = p.required_status;

CREATE OR REPLACE VIEW pricing.i66_pricing_comparisons AS
WITH params AS (
    SELECT statement_timestamp() AS evaluated_at
), anchor AS (
    SELECT
        params.evaluated_at,
        (
            SELECT max(v.interval_end_at)
            FROM pricing.trip_pricing_i66 v
            WHERE v.interval_end_at <= params.evaluated_at
              AND v.calculated_at <= params.evaluated_at
        ) AS anchor_interval_end_at
    FROM params
), anchor_bin AS (
    SELECT
        evaluated_at,
        anchor_interval_end_at,
        date_bin(
            interval '6 minutes',
            anchor_interval_end_at,
            timestamptz '2000-01-01 00:00:00+00'
        ) AS anchor_bin_start_at
    FROM anchor
), raw_targets AS (
    SELECT
        'current'::text AS comparison_kind,
        0 AS comparison_offset,
        anchor_bin.*,
        anchor_bin_start_at AS local_target,
        anchor_bin_start_at AS bin_start_at
    FROM anchor_bin
    UNION ALL
    SELECT
        'prior_cycle',
        offset_number,
        anchor_bin.*,
        anchor_bin_start_at - make_interval(mins => 6 * offset_number),
        anchor_bin_start_at - make_interval(mins => 6 * offset_number)
    FROM anchor_bin
    CROSS JOIN generate_series(1, 2) AS offsets(offset_number)
    UNION ALL
    SELECT
        'prior_week',
        offset_number,
        anchor_bin.*,
        (
            (anchor_bin_start_at AT TIME ZONE 'America/New_York')
            - make_interval(days => 7 * offset_number)
        ) AT TIME ZONE 'America/New_York',
        (
            (anchor_bin_start_at AT TIME ZONE 'America/New_York')
            - make_interval(days => 7 * offset_number)
        ) AT TIME ZONE 'America/New_York'
    FROM anchor_bin
    CROSS JOIN generate_series(1, 3) AS offsets(offset_number)
), targets AS (
    SELECT
        raw_targets.*,
        bin_start_at + interval '6 minutes' AS bin_end_at
    FROM raw_targets
    WHERE comparison_kind <> 'prior_week'
       OR bin_start_at AT TIME ZONE 'America/New_York'
          = (anchor_bin_start_at AT TIME ZONE 'America/New_York')
            - make_interval(days => 7 * comparison_offset)
), candidates AS (
    SELECT
        t.evaluated_at,
        t.comparison_kind,
        t.comparison_offset,
        t.anchor_interval_end_at,
        t.bin_start_at AS comparison_at,
        t.bin_start_at,
        t.bin_end_at,
        v.*,
        row_number() OVER (
            PARTITION BY v.start_zone_id, v.end_zone_id,
                         t.comparison_kind, t.comparison_offset
            ORDER BY v.interval_end_at DESC, v.calculated_at DESC
        ) AS candidate_rank
    FROM targets t
    JOIN pricing.trip_pricing_i66 v
      ON v.interval_end_at >= t.bin_start_at
     AND v.interval_end_at < t.bin_end_at
     AND v.interval_end_at <= t.evaluated_at
     AND v.calculated_at <= t.evaluated_at
)
SELECT
    evaluated_at,
    'i66'::text AS facility,
    'i66_observed'::text AS price_source,
    'observed'::text AS source_kind,
    comparison_kind,
    comparison_offset,
    anchor_interval_end_at,
    comparison_at,
    bin_start_at,
    bin_end_at,
    interval_end_at,
    calculated_at AS observed_at,
    NULL::integer AS od_pair_id,
    start_zone_id,
    end_zone_id,
    corridor_name,
    zone_toll_rate_usd AS price_usd,
    NOT (
        comparison_kind = 'current'
        AND evaluated_at - calculated_at > interval '30 minutes'
    ) AS available,
    CASE
        WHEN comparison_kind = 'current'
         AND evaluated_at - calculated_at > interval '30 minutes'
            THEN 'stale_observation'
    END AS availability_reason,
    NULL::text AS source_status,
    'source_observation'::text AS pricing_method,
    NULL::integer AS proxy_od_pair_id,
    start_zone_id AS source_start_zone_id,
    end_zone_id AS source_end_zone_id
FROM candidates
WHERE candidate_rank = 1;

CREATE OR REPLACE VIEW pricing.i95_i495_pricing_comparisons AS
WITH params AS (
    SELECT statement_timestamp() AS evaluated_at
), anchor AS (
    SELECT
        params.evaluated_at,
        (
            SELECT v.interval_end_at
            FROM pricing.trip_pricing_i95 v
            WHERE v.corridor_name IN ('I-95-NB', 'I-95-SB', 'I-495-NB', 'I-495-SB')
              AND v.interval_end_at <= params.evaluated_at
              AND v.calculated_at <= params.evaluated_at
            ORDER BY v.interval_end_at DESC
            LIMIT 1
        ) AS anchor_interval_end_at
    FROM params
), anchor_bin AS (
    SELECT
        evaluated_at,
        anchor_interval_end_at,
        date_bin(
            interval '10 minutes',
            anchor_interval_end_at,
            timestamptz '2000-01-01 00:00:00+00'
        ) AS anchor_bin_start_at
    FROM anchor
), raw_targets AS (
    SELECT
        'current'::text AS comparison_kind,
        0 AS comparison_offset,
        anchor_bin.*,
        anchor_bin_start_at AS bin_start_at
    FROM anchor_bin
    UNION ALL
    SELECT
        'prior_cycle',
        offset_number,
        anchor_bin.*,
        anchor_bin_start_at - make_interval(mins => 10 * offset_number)
    FROM anchor_bin
    CROSS JOIN generate_series(1, 2) AS offsets(offset_number)
    UNION ALL
    SELECT
        'prior_week',
        offset_number,
        anchor_bin.*,
        (
            (anchor_bin_start_at AT TIME ZONE 'America/New_York')
            - make_interval(days => 7 * offset_number)
        ) AT TIME ZONE 'America/New_York'
    FROM anchor_bin
    CROSS JOIN generate_series(1, 3) AS offsets(offset_number)
), targets AS (
    SELECT
        raw_targets.*,
        bin_start_at AS comparison_at,
        bin_start_at + interval '10 minutes' AS bin_end_at
    FROM raw_targets
    WHERE comparison_kind <> 'prior_week'
       OR bin_start_at AT TIME ZONE 'America/New_York'
          = (anchor_bin_start_at AT TIME ZONE 'America/New_York')
            - make_interval(days => 7 * comparison_offset)
), direction_status AS NOT MATERIALIZED (
    SELECT
        v.interval_end_at,
        CASE
            WHEN min(v.link_status) FILTER (WHERE v.od_pair_id = 1132) = 'NORTHBOUND_OPEN'
             AND max(v.link_status) FILTER (WHERE v.od_pair_id = 1132) = 'NORTHBOUND_OPEN'
             AND min(v.link_status) FILTER (WHERE v.od_pair_id = 1151) = 'CLOSED'
             AND max(v.link_status) FILTER (WHERE v.od_pair_id = 1151) = 'CLOSED'
                THEN 'NORTHBOUND_OPEN'
            WHEN min(v.link_status) FILTER (WHERE v.od_pair_id = 1132) = 'CLOSED'
             AND max(v.link_status) FILTER (WHERE v.od_pair_id = 1132) = 'CLOSED'
             AND min(v.link_status) FILTER (WHERE v.od_pair_id = 1151) = 'SOUTHBOUND_OPEN'
             AND max(v.link_status) FILTER (WHERE v.od_pair_id = 1151) = 'SOUTHBOUND_OPEN'
                THEN 'SOUTHBOUND_OPEN'
        END AS observed_direction
    FROM pricing.trip_pricing_i95 v
    JOIN targets t
      ON v.interval_end_at >= t.bin_start_at
     AND v.interval_end_at < t.bin_end_at
     AND v.interval_end_at <= t.evaluated_at
     AND v.calculated_at <= t.evaluated_at
    WHERE v.od_pair_id IN (1132, 1151)
    GROUP BY v.interval_end_at
), source_rows AS (
    SELECT
        t.evaluated_at,
        t.comparison_kind,
        t.comparison_offset,
        t.anchor_interval_end_at,
        t.comparison_at,
        t.bin_start_at,
        t.bin_end_at,
        'i95_observed'::text AS price_source,
        'observed'::text AS source_kind,
        v.od_pair_id,
        v.corridor_name,
        v.zone_toll_rate_usd AS price_usd,
        v.interval_end_at,
        v.calculated_at AS observed_at,
        v.link_status AS source_status,
        'source_observation'::text AS pricing_method,
        NULL::integer AS proxy_od_pair_id,
        v.start_zone_id AS source_start_zone_id,
        v.end_zone_id AS source_end_zone_id,
        CASE
            WHEN v.corridor_name = 'I-95-NB' THEN 'NORTHBOUND_OPEN'
            WHEN v.corridor_name = 'I-95-SB' THEN 'SOUTHBOUND_OPEN'
        END AS required_direction
    FROM targets t
    JOIN pricing.trip_pricing_i95 v
      ON v.interval_end_at >= t.bin_start_at
     AND v.interval_end_at < t.bin_end_at
     AND v.interval_end_at <= t.evaluated_at
     AND v.calculated_at <= t.evaluated_at
    WHERE v.corridor_name IN ('I-95-NB', 'I-95-SB', 'I-495-NB', 'I-495-SB')
    UNION ALL
    SELECT
        t.evaluated_at,
        t.comparison_kind,
        t.comparison_offset,
        t.anchor_interval_end_at,
        t.comparison_at,
        t.bin_start_at,
        t.bin_end_at,
        'i95_modeled',
        'modeled',
        v.od_pair_id,
        v.corridor_name,
        v.zone_toll_rate_usd,
        v.interval_end_at,
        v.calculated_at,
        v.link_status,
        v.pricing_method,
        v.proxy_od_pair_id,
        v.start_zone_id,
        v.end_zone_id,
        p.required_status
    FROM targets t
    JOIN pricing.modeled_trip_pricing_i95 v
      ON v.interval_end_at >= t.bin_start_at
     AND v.interval_end_at < t.bin_end_at
     AND v.interval_end_at <= t.evaluated_at
     AND v.calculated_at <= t.evaluated_at
    JOIN pricing.i95_modeled_od_proxy p ON p.target_od_pair_id = v.od_pair_id
), classified_source_rows AS NOT MATERIALIZED (
    SELECT
        source_rows.*,
        direction_status.observed_direction,
        CASE
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') = 1
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time < time '10:00'
                THEN 'NORTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') = 1
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time >= time '12:00'
                THEN 'SOUTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') BETWEEN 2 AND 5
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time < time '01:00'
                THEN 'SOUTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') BETWEEN 2 AND 5
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time >= time '02:30'
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time < time '10:00'
                THEN 'NORTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') BETWEEN 2 AND 5
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time >= time '12:00'
                THEN 'SOUTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') = 6
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time < time '14:00'
                THEN 'SOUTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') = 6
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time >= time '16:00'
                THEN 'NORTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') = 7
                THEN 'NORTHBOUND_OPEN'
        END AS canonical_direction
    FROM source_rows
    LEFT JOIN direction_status USING (interval_end_at)
), candidates AS (
    SELECT
        v.*,
        row_number() OVER (
            PARTITION BY v.price_source, v.od_pair_id,
                         v.comparison_kind, v.comparison_offset
            ORDER BY v.interval_end_at DESC, v.observed_at DESC,
                     v.source_start_zone_id, v.source_end_zone_id
        ) AS candidate_rank
    FROM classified_source_rows v
), selected AS (
    SELECT *
    FROM candidates
    WHERE candidate_rank = 1
      AND (
          corridor_name IN ('I-495-NB', 'I-495-SB')
          OR (required_direction = canonical_direction AND required_direction = observed_direction)
          OR (
              comparison_kind = 'current'
              AND observed_direction IS NOT NULL
              AND observed_direction IS DISTINCT FROM canonical_direction
          )
      )
)
SELECT
    evaluated_at,
    'i95_i495'::text AS facility,
    price_source,
    source_kind,
    comparison_kind,
    comparison_offset,
    anchor_interval_end_at,
    comparison_at,
    bin_start_at,
    bin_end_at,
    interval_end_at,
    observed_at,
    od_pair_id,
    NULL::integer AS start_zone_id,
    NULL::integer AS end_zone_id,
    corridor_name,
    price_usd,
    CASE
        WHEN comparison_kind = 'current'
         AND corridor_name IN ('I-95-NB', 'I-95-SB')
         AND observed_direction IS NOT NULL
         AND observed_direction IS DISTINCT FROM canonical_direction THEN false
        WHEN source_kind = 'modeled' AND price_usd IS NULL THEN false
        WHEN source_kind = 'observed'
         AND corridor_name = 'I-95-NB'
         AND source_status <> 'NORTHBOUND_OPEN' THEN false
        WHEN source_kind = 'observed'
         AND corridor_name = 'I-95-SB'
         AND source_status <> 'SOUTHBOUND_OPEN' THEN false
        WHEN comparison_kind = 'current'
         AND evaluated_at - observed_at > interval '30 minutes' THEN false
        ELSE true
    END AS available,
    CASE
        WHEN comparison_kind = 'current'
         AND corridor_name IN ('I-95-NB', 'I-95-SB')
         AND observed_direction IS NOT NULL
         AND observed_direction IS DISTINCT FROM canonical_direction
            THEN 'exceptional_i95_schedule'
        WHEN source_kind = 'modeled' AND price_usd IS NULL THEN 'facility_unavailable'
        WHEN source_kind = 'observed'
         AND corridor_name = 'I-95-NB'
         AND source_status <> 'NORTHBOUND_OPEN' THEN 'facility_unavailable'
        WHEN source_kind = 'observed'
         AND corridor_name = 'I-95-SB'
         AND source_status <> 'SOUTHBOUND_OPEN' THEN 'facility_unavailable'
        WHEN comparison_kind = 'current'
         AND evaluated_at - observed_at > interval '30 minutes' THEN 'stale_observation'
    END AS availability_reason,
    source_status,
    pricing_method,
    proxy_od_pair_id,
    source_start_zone_id,
    source_end_zone_id
FROM selected;

CREATE OR REPLACE VIEW pricing.i66_ballpark_samples AS
SELECT
    (v.interval_end_at AT TIME ZONE 'America/New_York')::date AS sample_date,
    extract(isodow FROM v.interval_end_at AT TIME ZONE 'America/New_York')::integer
        AS sample_isodow,
    date_bin(
        interval '6 minutes',
        v.interval_end_at,
        timestamptz '2000-01-01 00:00:00+00'
    ) AS bin_start_at,
    date_bin(
        interval '6 minutes',
        v.interval_end_at,
        timestamptz '2000-01-01 00:00:00+00'
    ) + interval '6 minutes' AS bin_end_at,
    v.interval_end_at,
    v.calculated_at AS observed_at,
    v.start_zone_id,
    v.end_zone_id,
    v.zone_toll_rate_usd AS price_usd,
    false AS uses_modeled,
    'source_observation'::text AS pricing_method
FROM pricing.trip_pricing_i66 AS v
WHERE (v.interval_end_at AT TIME ZONE 'America/New_York')::date
      BETWEEN (transaction_timestamp() AT TIME ZONE 'America/New_York')::date - 84
          AND (transaction_timestamp() AT TIME ZONE 'America/New_York')::date - 1
  AND v.interval_end_at <= transaction_timestamp()
  AND v.calculated_at <= transaction_timestamp();

CREATE OR REPLACE VIEW pricing.i95_i495_ballpark_samples AS
WITH requested_window AS (
    SELECT
        transaction_timestamp() AS evaluated_at,
        (transaction_timestamp() AT TIME ZONE 'America/New_York')::date - 84
            AS start_date,
        (transaction_timestamp() AT TIME ZONE 'America/New_York')::date - 1
            AS end_date
), direction_status AS NOT MATERIALIZED (
    SELECT
        v.interval_end_at,
        CASE
            WHEN min(v.link_status) FILTER (WHERE v.od_pair_id = 1132)
                    = 'NORTHBOUND_OPEN'
             AND max(v.link_status) FILTER (WHERE v.od_pair_id = 1132)
                    = 'NORTHBOUND_OPEN'
             AND min(v.link_status) FILTER (WHERE v.od_pair_id = 1151) = 'CLOSED'
             AND max(v.link_status) FILTER (WHERE v.od_pair_id = 1151) = 'CLOSED'
                THEN 'NORTHBOUND_OPEN'
            WHEN min(v.link_status) FILTER (WHERE v.od_pair_id = 1132) = 'CLOSED'
             AND max(v.link_status) FILTER (WHERE v.od_pair_id = 1132) = 'CLOSED'
             AND min(v.link_status) FILTER (WHERE v.od_pair_id = 1151)
                    = 'SOUTHBOUND_OPEN'
             AND max(v.link_status) FILTER (WHERE v.od_pair_id = 1151)
                    = 'SOUTHBOUND_OPEN'
                THEN 'SOUTHBOUND_OPEN'
        END AS observed_direction
    FROM pricing.trip_pricing_i95 AS v
    CROSS JOIN requested_window AS w
    WHERE v.od_pair_id IN (1132, 1151)
      AND (v.interval_end_at AT TIME ZONE 'America/New_York')::date
          BETWEEN w.start_date AND w.end_date
      AND v.interval_end_at <= w.evaluated_at
      AND v.calculated_at <= w.evaluated_at
    GROUP BY v.interval_end_at
), source_rows AS (
    SELECT
        v.interval_end_at,
        v.calculated_at AS observed_at,
        v.od_pair_id,
        v.corridor_name,
        v.zone_toll_rate_usd AS price_usd,
        false AS uses_modeled,
        'source_observation'::text AS pricing_method,
        NULL::integer AS proxy_od_pair_id,
        v.start_zone_id AS source_start_zone_id,
        v.end_zone_id AS source_end_zone_id,
        v.link_status AS source_status,
        CASE
            WHEN v.corridor_name = 'I-95-NB' THEN 'NORTHBOUND_OPEN'
            WHEN v.corridor_name = 'I-95-SB' THEN 'SOUTHBOUND_OPEN'
        END AS required_direction
    FROM pricing.trip_pricing_i95 AS v
    CROSS JOIN requested_window AS w
    WHERE v.corridor_name IN ('I-95-NB', 'I-95-SB', 'I-495-NB', 'I-495-SB')
      AND (v.interval_end_at AT TIME ZONE 'America/New_York')::date
          BETWEEN w.start_date AND w.end_date
      AND v.interval_end_at <= w.evaluated_at
      AND v.calculated_at <= w.evaluated_at

    UNION ALL

    SELECT
        v.interval_end_at,
        v.calculated_at,
        v.od_pair_id,
        v.corridor_name,
        v.zone_toll_rate_usd,
        true,
        v.pricing_method,
        v.proxy_od_pair_id,
        v.start_zone_id,
        v.end_zone_id,
        v.link_status,
        p.required_status
    FROM pricing.modeled_trip_pricing_i95 AS v
    JOIN pricing.i95_modeled_od_proxy AS p
      ON p.target_od_pair_id = v.od_pair_id
    CROSS JOIN requested_window AS w
    WHERE (v.interval_end_at AT TIME ZONE 'America/New_York')::date
          BETWEEN w.start_date AND w.end_date
      AND v.interval_end_at <= w.evaluated_at
      AND v.calculated_at <= w.evaluated_at
      AND v.zone_toll_rate_usd IS NOT NULL
), classified AS (
    SELECT
        source_rows.*,
        direction_status.observed_direction,
        CASE
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') = 1
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time < time '10:00'
                THEN 'NORTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') = 1
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time >= time '12:00'
                THEN 'SOUTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') BETWEEN 2 AND 5
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time < time '01:00'
                THEN 'SOUTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') BETWEEN 2 AND 5
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time >= time '02:30'
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time < time '10:00'
                THEN 'NORTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') BETWEEN 2 AND 5
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time >= time '12:00'
                THEN 'SOUTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') = 6
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time < time '14:00'
                THEN 'SOUTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') = 6
             AND (interval_end_at AT TIME ZONE 'America/New_York')::time >= time '16:00'
                THEN 'NORTHBOUND_OPEN'
            WHEN extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York') = 7
                THEN 'NORTHBOUND_OPEN'
        END AS canonical_direction
    FROM source_rows
    LEFT JOIN direction_status USING (interval_end_at)
)
SELECT
    (interval_end_at AT TIME ZONE 'America/New_York')::date AS sample_date,
    extract(isodow FROM interval_end_at AT TIME ZONE 'America/New_York')::integer
        AS sample_isodow,
    date_bin(
        interval '10 minutes', interval_end_at,
        timestamptz '2000-01-01 00:00:00+00'
    ) AS bin_start_at,
    date_bin(
        interval '10 minutes', interval_end_at,
        timestamptz '2000-01-01 00:00:00+00'
    ) + interval '10 minutes' AS bin_end_at,
    interval_end_at,
    observed_at,
    od_pair_id,
    price_usd,
    uses_modeled,
    pricing_method,
    proxy_od_pair_id,
    source_start_zone_id,
    source_end_zone_id
FROM classified
WHERE corridor_name IN ('I-495-NB', 'I-495-SB')
   OR (
       required_direction = canonical_direction
       AND required_direction = observed_direction
       AND (uses_modeled OR source_status = required_direction)
   );

COMMENT ON VIEW pricing.i95_modeled_od_proxy IS
    'Validated VDOT proxy products for 16 I-95 oracle OD IDs absent from VDOT history';
COMMENT ON VIEW pricing.modeled_trip_pricing_i95 IS
    'Direction-compatible historical ballpark prices for oracle-only I-95 OD IDs';
COMMENT ON VIEW pricing.modeled_current_trip_pricing_i95 IS
    'Direction-compatible current ballpark prices for oracle-only I-95 OD IDs';
COMMENT ON VIEW pricing.current_i95_direction IS
    'Latest known I-95 reversible direction from OD 1132/1151, with fail-safe diagnostic state';
COMMENT ON VIEW pricing.i66_pricing_comparisons IS
    'Current, two prior-cycle, and three prior-week I-66 observations in independent 6-minute bins';
COMMENT ON VIEW pricing.i95_i495_pricing_comparisons IS
    'Current, two prior-cycle, and three prior-week I-95/I-495 observations in 10-minute bins with canonical I-95 schedule enforcement';
COMMENT ON VIEW pricing.i66_ballpark_samples IS
    'Observed I-66 component prices from the latest 84 completed Eastern dates';
COMMENT ON VIEW pricing.i95_i495_ballpark_samples IS
    'Usable observed and provisional modeled I-95/I-495 component prices from the latest 84 completed Eastern dates';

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
