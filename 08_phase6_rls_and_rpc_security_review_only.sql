-- ==============================================================================
-- OILTRACE 2.0 — PHASE 6 SECURITY HARDENING: RLS, RPC & SCHEMA PERMISSIONS
-- Target: PostgreSQL / Supabase (PostgreSQL 14+)
-- Status: REVIEWABLE ONLY — DO NOT EXECUTE AGAINST PRODUCTION WITHOUT APPROVAL
-- Purpose:
--   1. Lock down SECURITY DEFINER RPCs (search_path + REVOKE PUBLIC/anon/auth).
--   2. Enable RLS and restrict service-only access on ai_detections and
--      ai_detections_orphan_archive.
--   3. Replace overly permissive "Public Read ... USING (true)" policies on all
--      7 core operational tables with strict backend-mediated access
--      (service_role only), since the OILTRACE frontend accesses data solely via
--      the FastAPI backend and should never expose raw Supabase tables to anon.
-- ==============================================================================

BEGIN;

-- ==============================================================================
-- 1. HARDEN FUNCTION SEARCH PATHS & RPC EXECUTE PRIVILEGES
-- ==============================================================================
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
          AND p.proname = 'update_updated_at_column'
    ) THEN
        ALTER FUNCTION public.update_updated_at_column() SET search_path = public, pg_temp;
        REVOKE ALL ON FUNCTION public.update_updated_at_column()
            FROM PUBLIC, anon, authenticated;
        GRANT EXECUTE ON FUNCTION public.update_updated_at_column()
            TO service_role;
    END IF;

    IF EXISTS (
        SELECT 1
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
          AND p.proname = 'persist_spill_detection_batch'
    ) THEN
        ALTER FUNCTION public.persist_spill_detection_batch(JSONB, JSONB)
            SET search_path = public, pg_temp;
        REVOKE ALL ON FUNCTION public.persist_spill_detection_batch(JSONB, JSONB)
            FROM PUBLIC, anon, authenticated;
        GRANT EXECUTE ON FUNCTION public.persist_spill_detection_batch(JSONB, JSONB)
            TO service_role;
    END IF;
END $$;

-- ==============================================================================
-- 2. ENABLE & LOCK DOWN RLS ON INTERNAL / ARCHIVE TABLES
-- ==============================================================================
ALTER TABLE IF EXISTS public.ai_detections ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Public Read ai_detections" ON public.ai_detections;
DROP POLICY IF EXISTS "Service Role Full Access ai_detections" ON public.ai_detections;
CREATE POLICY "Service Role Full Access ai_detections"
    ON public.ai_detections
    FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

DO $$
BEGIN
    IF to_regclass('public.ai_detections_orphan_archive') IS NOT NULL THEN
        ALTER TABLE public.ai_detections_orphan_archive ENABLE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS "Service Role Full Access ai_detections_orphan_archive"
            ON public.ai_detections_orphan_archive;
        CREATE POLICY "Service Role Full Access ai_detections_orphan_archive"
            ON public.ai_detections_orphan_archive
            FOR ALL
            TO service_role
            USING (true)
            WITH CHECK (true);
    END IF;
END $$;

-- ==============================================================================
-- 3. REPLACE PERMISSIVE PUBLIC ANON READ POLICIES WITH SERVICE-ROLE ONLY ACCESS
-- ==============================================================================
-- Frontend architecture verification: index.html calls FastAPI /api/* routes only
-- and never connects directly to Supabase PostgREST. Keeping anonymous SELECT
-- open allows unauthenticated bulk table scraping (vessels, AIS tracks, spills).
-- ==============================================================================

ALTER TABLE public.satellite_images ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.spills ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.vessels ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.vessel_positions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.spill_drift_points ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.attribution_scores ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.weather_ocean_data ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Public Read satellite_images" ON public.satellite_images;
DROP POLICY IF EXISTS "Public Read spills" ON public.spills;
DROP POLICY IF EXISTS "Public Read vessels" ON public.vessels;
DROP POLICY IF EXISTS "Public Read vessel_positions" ON public.vessel_positions;
DROP POLICY IF EXISTS "Public Read spill_drift_points" ON public.spill_drift_points;
DROP POLICY IF EXISTS "Public Read attribution_scores" ON public.attribution_scores;
DROP POLICY IF EXISTS "Public Read weather_ocean_data" ON public.weather_ocean_data;

DROP POLICY IF EXISTS "Service Role Full Access satellite_images" ON public.satellite_images;
DROP POLICY IF EXISTS "Service Role Full Access spills" ON public.spills;
DROP POLICY IF EXISTS "Service Role Full Access vessels" ON public.vessels;
DROP POLICY IF EXISTS "Service Role Full Access vessel_positions" ON public.vessel_positions;
DROP POLICY IF EXISTS "Service Role Full Access spill_drift_points" ON public.spill_drift_points;
DROP POLICY IF EXISTS "Service Role Full Access attribution_scores" ON public.attribution_scores;
DROP POLICY IF EXISTS "Service Role Full Access weather_ocean_data" ON public.weather_ocean_data;

CREATE POLICY "Service Role Full Access satellite_images"
    ON public.satellite_images FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY "Service Role Full Access spills"
    ON public.spills FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY "Service Role Full Access vessels"
    ON public.vessels FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY "Service Role Full Access vessel_positions"
    ON public.vessel_positions FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY "Service Role Full Access spill_drift_points"
    ON public.spill_drift_points FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY "Service Role Full Access attribution_scores"
    ON public.attribution_scores FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY "Service Role Full Access weather_ocean_data"
    ON public.weather_ocean_data FOR ALL TO service_role USING (true) WITH CHECK (true);

-- Explicit defense-in-depth privilege revocation from public/anon/authenticated
REVOKE ALL ON TABLE
    public.satellite_images,
    public.spills,
    public.vessels,
    public.vessel_positions,
    public.spill_drift_points,
    public.attribution_scores,
    public.weather_ocean_data,
    public.ai_detections
FROM anon, authenticated;

DO $$
BEGIN
    IF to_regclass('public.spills_active_verified') IS NOT NULL THEN
        REVOKE ALL ON TABLE public.spills_active_verified FROM PUBLIC, anon, authenticated;
        GRANT SELECT ON TABLE public.spills_active_verified TO service_role;
    END IF;
END $$;

COMMIT;

-- ==============================================================================
-- VERIFICATION QUERIES (READ-ONLY AFTER EXECUTION)
-- ==============================================================================
-- SELECT tablename, rowsecurity
-- FROM pg_tables
-- WHERE schemaname = 'public'
--   AND tablename IN (
--     'satellite_images', 'spills', 'vessels', 'vessel_positions',
--     'spill_drift_points', 'attribution_scores', 'weather_ocean_data',
--     'ai_detections', 'ai_detections_orphan_archive'
--   );
--
-- SELECT schemaname, tablename, policyname, roles, cmd, qual, with_check
-- FROM pg_policies
-- WHERE schemaname = 'public'
-- ORDER BY tablename, policyname;
--
-- SELECT p.proname, p.prosecdef, p.proconfig,
--        has_function_privilege('anon', p.oid, 'EXECUTE') AS anon_exec,
--        has_function_privilege('authenticated', p.oid, 'EXECUTE') AS auth_exec,
--        has_function_privilege('service_role', p.oid, 'EXECUTE') AS service_exec
-- FROM pg_proc p
-- JOIN pg_namespace n ON n.oid = p.pronamespace
-- WHERE n.nspname = 'public'
--   AND p.proname IN ('persist_spill_detection_batch', 'update_updated_at_column');
