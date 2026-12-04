-- ==============================================================================
-- OILTRACE 2.0 — PHASE 3 PRE- AND POST-MIGRATION VERIFICATION QUERIES (READ-ONLY)
-- ==============================================================================

-- 1. Table row counts
SELECT 'satellite_images' AS table_name, COUNT(*) AS row_count FROM satellite_images
UNION ALL SELECT 'ai_detections', COUNT(*) FROM ai_detections
UNION ALL SELECT 'spills', COUNT(*) FROM spills
UNION ALL SELECT 'vessels', COUNT(*) FROM vessels
UNION ALL SELECT 'vessel_positions', COUNT(*) FROM vessel_positions
UNION ALL SELECT 'spill_drift_points', COUNT(*) FROM spill_drift_points
UNION ALL SELECT 'attribution_scores', COUNT(*) FROM attribution_scores
UNION ALL SELECT 'weather_ocean_data', COUNT(*) FROM weather_ocean_data;

-- 2. Orphaned ai_detections count (expected: 109 pre-cleanup, 0 post-cleanup)
SELECT COUNT(*) AS orphaned_ai_detections
FROM ai_detections d
LEFT JOIN satellite_images s ON s.id = d.satellite_image_id
WHERE s.id IS NULL;

-- 3. Duplicate (mmsi, timestamp) vs (mmsi, timestamp, source, scenario_id) keys
SELECT COUNT(*) AS duplicate_mmsi_ts_groups
FROM (
    SELECT mmsi, timestamp
    FROM vessel_positions
    GROUP BY mmsi, timestamp
    HAVING COUNT(*) > 1
) sub;

-- Post-migration provenance identity check (run after 05 & 06 migrations):
-- SELECT COUNT(*) AS duplicate_provenance_keys
-- FROM (
--     SELECT mmsi, timestamp, source, scenario_id
--     FROM vessel_positions
--     GROUP BY mmsi, timestamp, source, scenario_id
--     HAVING COUNT(*) > 1
-- ) sub;

-- 4. Legacy vs Phase-2 spills classification breakdown (run after 04 migration):
-- SELECT COALESCE(investigation_mode, 'legacy_unmigrated') AS mode, COUNT(*)
-- FROM spills
-- GROUP BY 1;
