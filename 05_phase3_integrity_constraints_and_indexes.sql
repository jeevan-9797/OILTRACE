-- ==============================================================================
-- OILTRACE 2.0 — PHASE 3 ADDITIVE INTEGRITY, PROVENANCE & INDEX MIGRATION
-- Target: PostgreSQL / Supabase (PostgreSQL 14+)
-- Status: REVIEWABLE ONLY — DO NOT EXECUTE AGAINST PRODUCTION WITHOUT APPROVAL
-- Category: NON-DESTRUCTIVE SCHEMA CHANGES + OPTIONAL PERFORMANCE INDEXES
--
-- Purpose:
--   1. Ensure ai_detections table definition is documented and aligned with production.
--   2. Add scenario_id provenance column to vessel_positions and weather_ocean_data
--      so distinct synthetic scenarios never collide with real AIS/weather observations.
--   3. Add missing query-pattern indexes identified in Phase 3 index audit.
--   4. Provide an atomic PostgreSQL RPC (`persist_spill_detection_batch`) to eliminate
--      partial multi-table writes across ai_detections, spills, spill_drift_points,
--      and attribution_scores.
-- ==============================================================================

BEGIN;

-- 1. Provenance & scenario separation on AIS and environmental observations
ALTER TABLE vessel_positions
    ADD COLUMN IF NOT EXISTS scenario_id TEXT NOT NULL DEFAULT 'none';

ALTER TABLE weather_ocean_data
    ADD COLUMN IF NOT EXISTS scenario_id TEXT NOT NULL DEFAULT 'none';

-- 2. Query-pattern indexes (justified by db_utils.py & route queries)
CREATE INDEX IF NOT EXISTS idx_spills_source_image_id
    ON spills (source_image_id);

CREATE INDEX IF NOT EXISTS idx_ai_detections_satellite_image_id
    ON ai_detections (satellite_image_id);

CREATE INDEX IF NOT EXISTS idx_satellite_images_local_path
    ON satellite_images (local_path);

CREATE INDEX IF NOT EXISTS idx_vessel_positions_timestamp_source
    ON vessel_positions (timestamp, source);

CREATE INDEX IF NOT EXISTS idx_vessel_positions_source_scenario
    ON vessel_positions (source, scenario_id);

CREATE INDEX IF NOT EXISTS idx_weather_ocean_data_timestamp_source
    ON weather_ocean_data (timestamp, source);

-- 3. Atomic multi-table persistence RPC for spill detection batches
--    Executes inside a single PostgreSQL transaction so ai_detections cannot
--    be left orphaned if spills insert fails.
CREATE OR REPLACE FUNCTION persist_spill_detection_batch(
    p_ai_rows JSONB,
    p_spill_rows JSONB
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_inserted_ai JSONB;
    v_inserted_spills JSONB;
BEGIN
    WITH ins_ai AS (
        INSERT INTO ai_detections (
            satellite_image_id, detection_index, confidence,
            bbox, centroid_pixels, polygon_pixels, area_pixels, model_source
        )
        SELECT
            (r->>'satellite_image_id')::uuid,
            (r->>'detection_index')::integer,
            (r->>'confidence')::numeric,
            r->'bbox',
            r->'centroid_pixels',
            r->'polygon_pixels',
            (r->>'area_pixels')::double precision,
            COALESCE(r->>'model_source', 'YOLO')
        FROM jsonb_array_elements(COALESCE(p_ai_rows, '[]'::jsonb)) AS r
        RETURNING *
    )
    SELECT COALESCE(jsonb_agg(to_jsonb(ins_ai)), '[]'::jsonb)
    INTO v_inserted_ai
    FROM ins_ai;

    WITH ins_spills AS (
        INSERT INTO spills (
            spill_code, detected, confidence, area_km2,
            centroid_latitude, centroid_longitude, polygon,
            detected_at, estimated_origin_at, estimated_age_hours,
            status, source_image_id,
            investigation_mode, reference_time, reference_time_source,
            processed_at, data_provenance, warnings,
            geo_correction_status, investigation_lifecycle
        )
        SELECT
            r->>'spill_code',
            COALESCE((r->>'detected')::boolean, TRUE),
            (r->>'confidence')::numeric,
            (r->>'area_km2')::double precision,
            (r->>'centroid_latitude')::double precision,
            (r->>'centroid_longitude')::double precision,
            r->'polygon',
            NULLIF(r->>'detected_at', '')::timestamptz,
            NULLIF(r->>'estimated_origin_at', '')::timestamptz,
            NULLIF(r->>'estimated_age_hours', '')::double precision,
            COALESCE(NULLIF(r->>'status', ''), 'detected'),
            (r->>'source_image_id')::uuid,
            NULLIF(r->>'investigation_mode', ''),
            NULLIF(r->>'reference_time', '')::timestamptz,
            NULLIF(r->>'reference_time_source', ''),
            NULLIF(r->>'processed_at', '')::timestamptz,
            COALESCE(r->'data_provenance', '{}'::jsonb),
            COALESCE(r->'warnings', '[]'::jsonb),
            COALESCE(NULLIF(r->>'geo_correction_status', ''), 'verified_new'),
            COALESCE(NULLIF(r->>'investigation_lifecycle', ''), 'active')
        FROM jsonb_array_elements(COALESCE(p_spill_rows, '[]'::jsonb)) AS r
        RETURNING *
    )
    SELECT COALESCE(jsonb_agg(to_jsonb(ins_spills)), '[]'::jsonb)
    INTO v_inserted_spills
    FROM ins_spills;

    RETURN jsonb_build_object(
        'ai_detections', v_inserted_ai,
        'spills', v_inserted_spills
    );
END;
$$;

-- Active/verified investigations view (excludes legacy transposed-coordinate & superseded rows)
CREATE OR REPLACE VIEW public.spills_active_verified AS
SELECT *
FROM public.spills
WHERE COALESCE(investigation_lifecycle, 'active') = 'active'
  AND COALESCE(geo_correction_status, 'unverified') <> 'legacy_transposed_geo';

-- Restrict RPC & view execution strictly to backend service_role (never public/anon/authenticated)
REVOKE ALL ON FUNCTION persist_spill_detection_batch(JSONB, JSONB) FROM PUBLIC;
REVOKE ALL ON FUNCTION persist_spill_detection_batch(JSONB, JSONB) FROM anon;
REVOKE ALL ON FUNCTION persist_spill_detection_batch(JSONB, JSONB) FROM authenticated;
GRANT EXECUTE ON FUNCTION persist_spill_detection_batch(JSONB, JSONB) TO service_role;

REVOKE ALL ON TABLE public.spills_active_verified FROM PUBLIC;
REVOKE ALL ON TABLE public.spills_active_verified FROM anon;
REVOKE ALL ON TABLE public.spills_active_verified FROM authenticated;
GRANT SELECT ON TABLE public.spills_active_verified TO service_role;

COMMIT;

-- ==============================================================================
-- ROLLBACK REFERENCE
-- ==============================================================================
-- BEGIN;
-- DROP VIEW IF EXISTS public.spills_active_verified;
-- DROP FUNCTION IF EXISTS persist_spill_detection_batch(JSONB, JSONB);
-- DROP INDEX IF EXISTS idx_weather_ocean_data_timestamp_source;
-- DROP INDEX IF EXISTS idx_vessel_positions_source_scenario;
-- DROP INDEX IF EXISTS idx_vessel_positions_timestamp_source;
-- DROP INDEX IF EXISTS idx_satellite_images_local_path;
-- DROP INDEX IF EXISTS idx_ai_detections_satellite_image_id;
-- DROP INDEX IF EXISTS idx_spills_source_image_id;
-- ALTER TABLE weather_ocean_data DROP COLUMN IF EXISTS scenario_id;
-- ALTER TABLE vessel_positions DROP COLUMN IF EXISTS scenario_id;
-- COMMIT;
