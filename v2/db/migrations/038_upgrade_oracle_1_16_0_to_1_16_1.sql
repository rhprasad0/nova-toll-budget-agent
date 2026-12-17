\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = pg_catalog, pg_temp;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
SELECT pg_advisory_xact_lock(hashtext('tollchat-v2-oracle-schema-version'));
SET LOCAL ROLE oracle_owner;

DO $migration$
DECLARE current_version text;
BEGIN
    SELECT version INTO STRICT current_version FROM oracle.schema_version WHERE singleton;
    IF current_version NOT IN ('1.16.0', '1.16.1') THEN
        RAISE EXCEPTION 'expected oracle 1.16.0 or 1.16.1, got %', current_version;
    END IF;
END
$migration$;
CREATE OR REPLACE FUNCTION oracle.get_priced_route_distance_miles(
    facility_legs jsonb
) RETURNS numeric
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    leg_count integer;
    segment_count integer;
    distance_count integer;
    distance_miles numeric;
BEGIN
    IF jsonb_typeof(facility_legs) <> 'array'
       OR EXISTS (
           SELECT 1
           FROM jsonb_array_elements(facility_legs) AS leg(value)
           WHERE jsonb_typeof(leg.value) <> 'object'
              OR jsonb_typeof(leg.value->'point_ids') <> 'array'
              OR jsonb_array_length(leg.value->'point_ids') <> 2
              OR jsonb_typeof(leg.value->'point_ids'->0) <> 'string'
              OR jsonb_typeof(leg.value->'point_ids'->1) <> 'string'
       ) THEN
        RAISE EXCEPTION 'facility legs are malformed';
    END IF;

    leg_count := jsonb_array_length(facility_legs);
    IF leg_count = 0 THEN
        RETURN 0;
    END IF;

    SELECT
        count(*),
        count(oracle.ST_Distance(origin.location, destination.location, true)),
        sum(oracle.ST_Distance(origin.location, destination.location, true))
            / 1609.344
    INTO segment_count, distance_count, distance_miles
    FROM (
        SELECT DISTINCT leg.value->'point_ids' AS point_ids
        FROM jsonb_array_elements(facility_legs) AS leg(value)
    ) AS segment
    LEFT JOIN oracle.toll_route_point AS origin
      ON origin.point_id = segment.point_ids->>0
    LEFT JOIN oracle.toll_route_point AS destination
      ON destination.point_id = segment.point_ids->>1;

    RETURN CASE WHEN distance_count = segment_count THEN distance_miles ELSE NULL END;
END
$function$;
DO $postcheck$
DECLARE
    leg jsonb := (
        SELECT jsonb_build_object('point_ids', jsonb_build_array(min(point_id), max(point_id)))
        FROM oracle.toll_route_point
    );
BEGIN
    IF oracle.get_priced_route_distance_miles(jsonb_build_array(leg)) IS NULL
       OR oracle.get_priced_route_distance_miles(jsonb_build_array(leg, leg))
       IS DISTINCT FROM oracle.get_priced_route_distance_miles(jsonb_build_array(leg)) THEN
        RAISE EXCEPTION 'priced route distance counts a repeated segment more than once';
    END IF;
    IF oracle.get_priced_route_distance_miles('[]'::jsonb) <> 0 THEN
        RAISE EXCEPTION 'empty priced route distance is not zero';
    END IF;
END
$postcheck$;
UPDATE oracle.schema_version SET version = '1.16.1' WHERE singleton AND version = '1.16.0';
COMMIT;
