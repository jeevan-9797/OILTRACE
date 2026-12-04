-- ==============================================================================
-- OILTRACE 2.0 — PHASE 3 DATA CLEANUP & CONSTRAINTS (REQUIRES EXPLICIT APPROVAL)
-- Target: PostgreSQL / Supabase (PostgreSQL 14+)
-- Status: REVIEWABLE ONLY — DO NOT EXECUTE WITHOUT BACKUP & APPROVAL
--
-- Prerequisites:
--   1. Full logical backup / export completed.
--   2. 04_phase2_investigation_provenance_migration.sql applied.
--   3. 05_phase3_integrity_constraints_and_indexes.sql applied.
-- ==============================================================================

BEGIN;

-- ==============================================================================
-- PART A: ARCHIVE & REMEDIATE ORPHANED ai_detections (109 observed rows)
-- ==============================================================================
-- Create non-destructive archive table before removing unreferenced orphans.
CREATE TABLE IF NOT EXISTS ai_detections_orphan_archive (
    archived_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    archive_reason TEXT NOT NULL,
    LIKE ai_detections INCLUDING DEFAULTS
);

INSERT INTO ai_detections_orphan_archive (
    archive_reason,
    id, satellite_image_id, detection_index, confidence,
    bbox, centroid_pixels, polygon_pixels, area_pixels, model_source, created_at
)
SELECT
    'orphan_missing_satellite_image_id_phase3_cleanup',
    d.id, d.satellite_image_id, d.detection_index, d.confidence,
    d.bbox, d.centroid_pixels, d.polygon_pixels, d.area_pixels, d.model_source, d.created_at
FROM ai_detections d
LEFT JOIN satellite_images s ON s.id = d.satellite_image_id
WHERE s.id IS NULL
ON CONFLICT DO NOTHING;

-- Delete ONLY rows confirmed archived in ai_detections_orphan_archive
DELETE FROM ai_detections d
WHERE NOT EXISTS (
    SELECT 1 FROM satellite_images s WHERE s.id = d.satellite_image_id
)
AND EXISTS (
    SELECT 1 FROM ai_detections_orphan_archive a WHERE a.id = d.id
);

-- Enforce foreign key integrity going forward (prevents future orphan detections)
ALTER TABLE ai_detections
    ADD CONSTRAINT fk_ai_detections_satellite_image
    FOREIGN KEY (satellite_image_id)
    REFERENCES satellite_images(id)
    ON DELETE RESTRICT;

-- ==============================================================================
-- PART B: ISOLATE CONFLICTING CYPRUS AIS SCENARIO TRACKS (160 conflicting keys)
-- ==============================================================================
-- Audit proved all 160 duplicate (mmsi, timestamp) pairs are conflicting tracks
-- seeded simultaneously for two distinct Cyprus regions (~34.45E vs ~35.39E),
-- NOT exact duplicates. Preserve both scenarios by assigning explicit scenario_id
-- rather than arbitrarily deleting one scenario.
UPDATE vessel_positions
SET scenario_id = 'demo_nc0023_cyprus_east'
WHERE source = 'sample_ais'
  AND latitude BETWEEN 34.0 AND 37.0
  AND longitude >= 35.0;

UPDATE vessel_positions
SET scenario_id = 'demo_oc0001_cyprus_karpas'
WHERE source = 'sample_ais'
  AND latitude BETWEEN 34.0 AND 37.0
  AND longitude < 35.0;

UPDATE vessel_positions
SET scenario_id = 'seed_sp001_mumbai'
WHERE source = 'sample_ais'
  AND latitude BETWEEN 18.0 AND 20.0
  AND longitude BETWEEN 72.0 AND 74.0;

-- Collapse ONLY true exact duplicates within the same (mmsi, timestamp, source, scenario_id)
DELETE FROM vessel_positions vp
USING (
    SELECT
        id,
        ROW_NUMBER() OVER (
            PARTITION BY mmsi, timestamp, source, scenario_id,
                         latitude, longitude, speed_knots, heading_deg, course_deg
            ORDER BY id ASC
        ) AS rn
    FROM vessel_positions
) dup
WHERE vp.id = dup.id
  AND dup.rn > 1;

-- Add provenance-aware uniqueness constraint + PostgreSQL 14+ NULL-safe index guard
ALTER TABLE vessel_positions
    ADD CONSTRAINT uq_vessel_positions_identity
    UNIQUE (mmsi, timestamp, source, scenario_id);

CREATE UNIQUE INDEX IF NOT EXISTS uq_vessel_positions_identity_nonnull
    ON vessel_positions (mmsi, timestamp, source, COALESCE(scenario_id, 'none'));

-- ==============================================================================
-- PART C: SAFE LEGACY GEOGRAPHIC PRESERVATION (NO IN-PLACE COORDINATE SWAPPING)
-- ==============================================================================
-- Audit proved 22/22 legacy DARTIS satellite_images and 522 linked spills were
-- computed with transposed (lat/lon) coordinates and hardcoded 2019-04-13 timestamps.
-- CRITICAL: Never swap lat/lon in place, because linked spill_drift_points and
-- attribution_scores were derived under the erroneous geography.
-- Strategy: Preserve original records & evidence verbatim, mark them explicitly as
-- legacy_unverified / legacy_transposed_geo, and require reprocessing of original
-- imagery into newly versioned rows linked via superseded_by_* columns.

UPDATE satellite_images
SET
    geo_correction_status = 'legacy_transposed_geo',
    acquisition_time_verified = FALSE,
    acquisition_time_source = 'legacy_hardcoded_2019_transposed',
    metadata_source = COALESCE(metadata_source, 'legacy_production_transposed_pre_phase5')
WHERE provider ILIKE '%DARTIS%'
  AND COALESCE(geo_correction_status, 'unverified') NOT IN ('verified_reprocessed', 'verified_new', 'seed_fixture');

UPDATE satellite_images
SET
    geo_correction_status = 'seed_fixture',
    acquisition_time_source = 'seed_fixture',
    metadata_source = COALESCE(metadata_source, '02_seed_data.sql')
WHERE id = 'a1b2c3d4-e5f6-4a5b-8c9d-0e1f2a3b4c5d';

UPDATE spills s
SET
    geo_correction_status = 'legacy_transposed_geo',
    investigation_lifecycle = CASE
        WHEN s.superseded_by_spill_id IS NOT NULL THEN 'superseded'
        ELSE 'legacy_unverified'
    END,
    data_provenance = COALESCE(s.data_provenance, '{}'::jsonb) || jsonb_build_object(
        'geo_correction_status', 'legacy_transposed_geo',
        'legacy_preserved', TRUE,
        'evidence_validity', 'calculated_with_transposed_coordinates_do_not_rely',
        'reprocess_required', TRUE
    ),
    warnings = CASE
        WHEN COALESCE(s.warnings, '[]'::jsonb) @> '["Legacy pre-Phase-5 spill computed with transposed DARTIS coordinates; original evidence preserved as unverified pending image reprocessing."]'::jsonb
        THEN COALESCE(s.warnings, '[]'::jsonb)
        ELSE COALESCE(s.warnings, '[]'::jsonb) || '["Legacy pre-Phase-5 spill computed with transposed DARTIS coordinates; original evidence preserved as unverified pending image reprocessing."]'::jsonb
    END
FROM satellite_images si
WHERE s.source_image_id = si.id
  AND si.geo_correction_status = 'legacy_transposed_geo';

UPDATE spills
SET
    geo_correction_status = 'seed_fixture',
    investigation_lifecycle = 'active'
WHERE spill_code = 'SP-001'
  AND source_image_id = 'a1b2c3d4-e5f6-4a5b-8c9d-0e1f2a3b4c5d';

COMMIT;
