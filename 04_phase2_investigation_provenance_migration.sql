-- ==============================================================================
-- OILTRACE 2.0 — PHASE 2 ADDITIVE MIGRATION (REVIEWABLE ONLY — DO NOT RUN ON PROD YET)
-- Target: PostgreSQL / Supabase (PostgreSQL 14+)
-- Purpose:
--   1. Allow satellite_images.acquired_at to be NULL when verified SAR acquisition
--      timestamps are unavailable (eliminating fabricated 2019 timestamps).
--   2. Track explicit acquisition verification provenance on satellite_images.
--   3. Track investigation_mode, reference_time, reference_time_source,
--      processed_at, data_provenance, and warnings on spills without
--      reinterpreting historical detected_at rows.
-- Backward Compatibility:
--   - Additive only; existing columns (acquired_at, detected_at, estimated_origin_at)
--     keep their names, types, and existing historical row values intact.
--   - Legacy queries reading detected_at or estimated_origin_at continue to work.
-- Rollback Strategy:
--   - See ROLLBACK section at bottom (note: dropping NOT NULL rollback requires
--     handling any rows inserted with acquired_at IS NULL first).
-- ==============================================================================

BEGIN;

-- 1. satellite_images: allow honest NULL when acquisition time is unknown
ALTER TABLE satellite_images
    ALTER COLUMN acquired_at DROP NOT NULL;

ALTER TABLE satellite_images
    ADD COLUMN IF NOT EXISTS acquisition_time_verified BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS acquisition_time_source TEXT NOT NULL DEFAULT 'unknown',
    ADD COLUMN IF NOT EXISTS metadata_source TEXT,
    ADD COLUMN IF NOT EXISTS geo_correction_status TEXT NOT NULL DEFAULT 'unverified',
    ADD COLUMN IF NOT EXISTS superseded_by_image_id UUID REFERENCES satellite_images(id) ON DELETE SET NULL;

-- Mark pre-existing seed row SP-001 explicitly without altering its timestamp
UPDATE satellite_images
SET
    acquisition_time_source = 'seed_fixture',
    metadata_source = '02_seed_data.sql',
    geo_correction_status = 'seed_fixture'
WHERE id = 'a1b2c3d4-e5f6-4a5b-8c9d-0e1f2a3b4c5d'
  AND acquisition_time_source = 'unknown';

-- 2. spills: separate processed_at and reference_time / investigation_mode / legacy geo provenance
ALTER TABLE spills
    ADD COLUMN IF NOT EXISTS investigation_mode TEXT CHECK (investigation_mode IN ('demo', 'historical', 'live')),
    ADD COLUMN IF NOT EXISTS reference_time TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS reference_time_source TEXT,
    ADD COLUMN IF NOT EXISTS processed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS data_provenance JSONB DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS warnings JSONB DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS geo_correction_status TEXT NOT NULL DEFAULT 'unverified',
    ADD COLUMN IF NOT EXISTS investigation_lifecycle TEXT NOT NULL DEFAULT 'active' CHECK (investigation_lifecycle IN ('active', 'legacy_unverified', 'superseded')),
    ADD COLUMN IF NOT EXISTS superseded_by_spill_id UUID REFERENCES spills(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_spills_investigation_mode
    ON spills (investigation_mode);

CREATE INDEX IF NOT EXISTS idx_spills_reference_time
    ON spills (reference_time DESC);

CREATE INDEX IF NOT EXISTS idx_spills_lifecycle_geo
    ON spills (investigation_lifecycle, geo_correction_status);

COMMIT;

-- ==============================================================================
-- ROLLBACK REFERENCE (Execute manually ONLY if reverting this migration)
-- ==============================================================================
-- BEGIN;
-- DROP INDEX IF EXISTS idx_spills_lifecycle_geo;
-- DROP INDEX IF EXISTS idx_spills_reference_time;
-- DROP INDEX IF EXISTS idx_spills_investigation_mode;
-- ALTER TABLE spills
--     DROP COLUMN IF EXISTS superseded_by_spill_id,
--     DROP COLUMN IF EXISTS investigation_lifecycle,
--     DROP COLUMN IF EXISTS geo_correction_status,
--     DROP COLUMN IF EXISTS warnings,
--     DROP COLUMN IF EXISTS data_provenance,
--     DROP COLUMN IF EXISTS processed_at,
--     DROP COLUMN IF EXISTS reference_time_source,
--     DROP COLUMN IF EXISTS reference_time,
--     DROP COLUMN IF EXISTS investigation_mode;
-- ALTER TABLE satellite_images
--     DROP COLUMN IF EXISTS superseded_by_image_id,
--     DROP COLUMN IF EXISTS geo_correction_status,
--     DROP COLUMN IF EXISTS metadata_source,
--     DROP COLUMN IF EXISTS acquisition_time_source,
--     DROP COLUMN IF EXISTS acquisition_time_verified;
-- -- Note: Re-enabling NOT NULL on satellite_images.acquired_at requires
-- -- removing or backfilling any rows where acquired_at IS NULL.
-- COMMIT;
