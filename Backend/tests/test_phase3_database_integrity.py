from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from unittest.mock import MagicMock, patch
import uuid

from fastapi.testclient import TestClient
from httpx import ReadError, ReadTimeout
from postgrest.exceptions import APIError
import pytest

from app.main import app
from app.core.db_utils import (
    DEFAULT_PAGE_SIZE,
    fetch_all_paginated,
    fetch_vessel_positions_window,
    inspect_and_deduplicate_ais_rows,
)
from app.core.investigation_context import (
    InvestigationMode,
    reconstruct_investigation_context_from_spill,
)
from app.services.georeferencing.dartis import validate_metadata_catalog
from app.services.spill_detection_service import PersistenceOutcomeUncertain, detect_spill
from tests.conftest import missing_batch_rpc


REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_IMAGES = Path(__file__).resolve().parent / "fixtures" / "images"
POSITIVE_IMAGE = FIXTURE_IMAGES / "oc-0001.jpg"
NEGATIVE_IMAGE = FIXTURE_IMAGES / "nc-0001-00-000001.jpg"


class _StatefulQuery:
    def __init__(self, store, table_name: str):
        self._store = store
        self._table = table_name
        self._op = "select"
        self._filters = []
        self._in_filters = []
        self._order = []
        self._limit = None
        self._range = None
        self._payload = None
        self._on_conflict = None

    def select(self, *_args, **_kwargs):
        self._op = "select"
        return self

    def insert(self, payload):
        self._op = "insert"
        self._payload = payload
        return self

    def upsert(self, payload, on_conflict=None):
        self._op = "upsert"
        self._payload = payload
        self._on_conflict = on_conflict
        return self

    def delete(self):
        self._op = "delete"
        return self

    def eq(self, col, val):
        self._filters.append(("eq", col, val))
        return self

    def gte(self, col, val):
        self._filters.append(("gte", col, val))
        return self

    def lte(self, col, val):
        self._filters.append(("lte", col, val))
        return self

    def in_(self, col, vals):
        self._in_filters.append((col, set(vals)))
        return self

    def order(self, col, desc=False):
        self._order.append((col, desc))
        return self

    def limit(self, n):
        self._limit = n
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    def execute(self):
        if self._table in self._store.fail_on_op and self._op == self._store.fail_on_op[self._table]:
            raise RuntimeError(f"Simulated DB {self._op} failure on {self._table}")

        rows = self._store.tables[self._table]

        if self._op == "insert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            inserted = []
            for item in items:
                rec = dict(item)
                if self._table in ("satellite_images", "ai_detections", "spills") and "id" not in rec:
                    rec["id"] = str(uuid.uuid4())
                elif self._table in ("vessel_positions", "spill_drift_points", "attribution_scores", "weather_ocean_data") and "id" not in rec:
                    self._store._seq[self._table] += 1
                    rec["id"] = self._store._seq[self._table]
                if self._table in ("satellite_images", "ai_detections", "spills", "attribution_scores") and "created_at" not in rec:
                    rec["created_at"] = datetime.now(timezone.utc).isoformat()
                rows.append(rec)
                inserted.append(dict(rec))
            return MagicMock(data=inserted)

        if self._op == "upsert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            upserted = []
            for item in items:
                rec = dict(item)
                if self._table == "attribution_scores":
                    rows[:] = [
                        r for r in rows
                        if not (r.get("spill_id") == rec.get("spill_id") and str(r.get("mmsi")) == str(rec.get("mmsi")))
                    ]
                if "id" not in rec:
                    self._store._seq[self._table] += 1
                    rec["id"] = self._store._seq[self._table]
                rows.append(rec)
                upserted.append(dict(rec))
            return MagicMock(data=upserted)

        if self._op == "delete":
            kept = []
            deleted = []
            for r in rows:
                if self._matches(r):
                    deleted.append(r)
                else:
                    kept.append(r)
            self._store.tables[self._table] = kept
            return MagicMock(data=deleted)

        # select
        matched = [dict(r) for r in rows if self._matches(r)]
        for col, desc in reversed(self._order):
            def _sort_key(r, c=col):
                v = r.get(c)
                if v is None:
                    return (2, 0, "")
                if isinstance(v, (int, float)):
                    return (0, float(v), "")
                return (1, 0, str(v))
            matched.sort(key=_sort_key, reverse=desc)
        if self._range is not None:
            s, e = self._range
            matched = matched[s : e + 1]
        elif self._limit is not None:
            matched = matched[: self._limit]
        return MagicMock(data=matched)

    def _matches(self, row: dict) -> bool:
        for op, col, val in self._filters:
            rv = row.get(col)
            if op == "eq" and str(rv) != str(val):
                return False
            if op == "gte" and (rv is None or str(rv) < str(val)):
                return False
            if op == "lte" and (rv is None or str(rv) > str(val)):
                return False
        for col, vals in self._in_filters:
            if row.get(col) not in vals:
                return False
        return True


class InMemorySupabaseStore:
    def rpc(self, name, params):
        raise missing_batch_rpc()

    def __init__(self):
        self.tables = {
            "satellite_images": [],
            "ai_detections": [],
            "spills": [],
            "vessels": [],
            "vessel_positions": [],
            "spill_drift_points": [],
            "attribution_scores": [],
            "weather_ocean_data": [],
        }
        self._seq = {k: 0 for k in self.tables}
        self.fail_on_op = {}

    def table(self, name: str):
        return _StatefulQuery(self, name)


# =====================================================================
# STEP 13 & 20: PAGINATION BEYOND 1,000 ROWS (0, 1, 999, 1000, 1001, 2500)
# =====================================================================

@pytest.mark.parametrize("total_rows", [0, 1, 999, 1000, 1001, 2500])
def test_pagination_across_page_boundaries(total_rows):
    store = InMemorySupabaseStore()
    now = datetime(2026, 9, 26, 12, 0, 0, tzinfo=timezone.utc)
    for i in range(total_rows):
        store.tables["vessel_positions"].append({
            "id": i + 1,
            "mmsi": 211234567,
            "timestamp": now.isoformat(),
            "latitude": 35.80,
            "longitude": 34.45,
            "source": "real_ais",
        })

    rows = fetch_all_paginated(
        lambda: store.table("vessel_positions").select("*").order("id", desc=False),
        page_size=DEFAULT_PAGE_SIZE,
        dedup_key="id",
    )
    assert len(rows) == total_rows
    if total_rows > 0:
        ids = [r["id"] for r in rows]
        assert ids == list(range(1, total_rows + 1))


def test_matching_ais_retrieved_beyond_first_1000_page():
    store = InMemorySupabaseStore()
    ref = datetime(2026, 9, 26, 12, 0, 0, tzinfo=timezone.utc)
    # 1,400 out-of-window rows first, then 1 matching row at id=1401 (page 2!)
    for i in range(1400):
        store.tables["vessel_positions"].append({
            "id": i + 1,
            "mmsi": 999000001,
            "timestamp": (ref - timedelta(days=30)).isoformat(),
            "latitude": 10.0,
            "longitude": 10.0,
            "source": "real_ais",
        })
    store.tables["vessel_positions"].append({
        "id": 1401,
        "mmsi": 211234567,
        "timestamp": (ref - timedelta(minutes=15)).isoformat(),
        "latitude": 35.801,
        "longitude": 34.458,
        "speed_knots": 6.0,
        "source": "real_ais",
    })
    store.tables["vessels"].append({"mmsi": 211234567, "name": "BEYOND PAGE ONE"})

    # Test fetch_vessel_positions_window directly
    windowed = fetch_vessel_positions_window(store, reference_time=ref, window_hours=24.0)
    assert len(windowed) == 1
    assert windowed[0]["id"] == 1401

    # Also test fetch_all_paginated without windowing (>1000 rows)
    all_rows = fetch_all_paginated(
        lambda: store.table("vessel_positions").select("*").order("id", desc=False),
        page_size=1000,
    )
    assert len(all_rows) == 1401
    assert any(r["id"] == 1401 for r in all_rows)


# =====================================================================
# STEP 8, 9, 10, 11 & 20: ORPHANS, PARTIAL WRITES, DUPLICATES & CONFLICTS
# =====================================================================

def test_orphan_prevention_compensating_cleanup_on_spill_insert_failure():
    store = InMemorySupabaseStore()
    store.fail_on_op["spills"] = "insert"

    with patch("app.services.spill_detection_service.supabase", store):
        with pytest.raises(RuntimeError, match="Simulated DB insert failure on spills"):
            detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="demo")

    # Compensating cleanup must leave 0 orphaned ai_detections
    assert len(store.tables["ai_detections"]) == 0
    assert len(store.tables["spills"]) == 0


def test_partial_ingestion_when_drift_write_fails_preserves_spills_explicitly():
    store = InMemorySupabaseStore()
    store.fail_on_op["spill_drift_points"] = "insert"

    with patch("app.services.spill_detection_service.supabase", store):
        res = detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="demo")

    assert res["spills_created"] >= 1
    assert len(store.tables["spills"]) == res["spills_created"]
    assert res["persistence_status"] == "partial_write_drift_failed"
    assert any("drift trajectory insert failed" in w for w in res["warnings"])


def test_ais_exact_duplicate_vs_conflicting_observation_detection():
    rows = [
        # Exact duplicate pair
        {"id": 1, "mmsi": 211234567, "timestamp": "2026-09-26T12:00:00Z", "latitude": 35.80, "longitude": 34.45, "speed_knots": 10.0, "source": "real_ais", "scenario_id": "none"},
        {"id": 2, "mmsi": 211234567, "timestamp": "2026-09-26T12:00:00+00:00", "latitude": 35.80, "longitude": 34.45, "speed_knots": 10.0, "source": "real_ais", "scenario_id": "none"},
        # Conflicting pair in same key
        {"id": 3, "mmsi": 355987654, "timestamp": "2026-09-26T12:00:00Z", "latitude": 35.90, "longitude": 34.40, "speed_knots": 16.5, "source": "real_ais", "scenario_id": "none"},
        {"id": 4, "mmsi": 355987654, "timestamp": "2026-09-26T12:00:00Z", "latitude": 35.95, "longitude": 35.39, "speed_knots": 14.0, "source": "real_ais", "scenario_id": "none"},
        # Distinct scenario_id -> not a duplicate
        {"id": 5, "mmsi": 211234567, "timestamp": "2026-09-26T12:00:00Z", "latitude": 35.93, "longitude": 35.39, "speed_knots": 14.2, "source": "sample_ais", "scenario_id": "demo_nc0023"},
    ]
    deduped, summary = inspect_and_deduplicate_ais_rows(rows)
    assert summary["exact_duplicates_collapsed"] == 1
    assert summary["conflicting_group_count"] == 1
    assert len(deduped) == 4


# =====================================================================
# STEP 6, 7, 19 & 21: PERSISTENCE, RESTART RETRIEVAL & LEGACY COMPATIBILITY
# =====================================================================

def test_e2e_persistence_and_retrieval_after_simulated_restart():
    store = InMemorySupabaseStore()
    with patch("app.services.spill_detection_service.supabase", store):
        created = detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="demo")

    assert created["spills_created"] >= 1
    assert created["persistence_status"] == "complete"
    spill_code = created["detections"][0]["spill_code"]

    # Verify stored DB rows carry full Phase 2/4 provenance & recovered acquired_at
    assert len(store.tables["satellite_images"]) == 1
    sat_row = store.tables["satellite_images"][0]
    assert sat_row["acquired_at"] == "2019-01-01T03:42:35+00:00"
    assert sat_row["acquisition_time_verified"] is True
    stored_spill = next(s for s in store.tables["spills"] if s["spill_code"] == spill_code)
    assert stored_spill["investigation_mode"] == "demo"
    assert stored_spill["reference_time"] == "2026-09-26T12:00:00+00:00"
    assert stored_spill["data_provenance"]["scenario_id"] == "demo_oc_0001_levantine"

    # Simulate application restart: fresh TestClient querying only persisted store
    fresh_client = TestClient(app)
    with patch("app.api.routes.spill_details.supabase", store), \
         patch("app.api.routes.attribution.supabase", store), \
         patch("app.api.routes.drift.supabase", store):
        det_resp = fresh_client.get(f"/api/spills/{spill_code}")
        attr_resp = fresh_client.get(f"/api/spills/{spill_code}/attribution")
        drift_resp = fresh_client.get(f"/api/spills/{spill_code}/drift")

    assert det_resp.status_code == 200
    assert attr_resp.status_code == 200
    assert drift_resp.status_code == 200

    det = det_resp.json()
    attr = attr_resp.json()
    drift = drift_resp.json()

    assert det["investigation_mode"] == attr["investigation_mode"] == drift["investigation_mode"] == "demo"
    assert det["reference_time"] == attr["reference_time"] == drift["reference_time"] == "2026-09-26T12:00:00+00:00"
    assert det["is_simulated"] is True
    assert det["acquired_at"] == "2019-01-01T03:42:35+00:00"
    assert det["acquisition_time_verified"] is True
    assert det["environment"]["status"] == drift["status"] == "normal"
    assert attr["candidates"][0]["vessel_name"] == "VESSEL ALPHA"
    assert det["attribution"]["top_candidate"]["vessel_name"] == "VESSEL ALPHA"


def test_legacy_sp001_compatibility_and_not_classified_as_live():
    store = InMemorySupabaseStore()
    store.tables["satellite_images"].append({
        "id": "a1b2c3d4-e5f6-4a5b-8c9d-0e1f2a3b4c5d",
        "provider": "Copernicus / ESA",
        "satellite": "Sentinel-1A",
        "sensor": "SAR (C-Band Synthetic Aperture Radar)",
        "acquired_at": "2026-08-24T06:15:00+00:00",
        "latitude": 18.92,
        "longitude": 72.75,
        "local_path": "/data/satellite_cache/20260824_S1A_IW_GRDH_SP001.png",
        "metadata": {},
    })
    store.tables["spills"].append({
        "id": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
        "spill_code": "SP-001",
        "detected": True,
        "confidence": 0.945,
        "area_km2": 14.85,
        "centroid_latitude": 18.92,
        "centroid_longitude": 72.75,
        "polygon": {"type": "Polygon", "coordinates": [[[72.73, 18.93], [72.76, 18.92], [72.73, 18.93]]]},
        "detected_at": "2026-08-24T06:30:00+00:00",
        "estimated_origin_at": "2026-08-24T01:15:00+00:00",
        "estimated_age_hours": 5.25,
        "status": "investigating",
        "source_image_id": "a1b2c3d4-e5f6-4a5b-8c9d-0e1f2a3b4c5d",
        "created_at": "2026-09-14T14:57:15+00:00",
    })
    store.tables["weather_ocean_data"].append({
        "id": 1,
        "timestamp": "2026-08-24T01:00:00+00:00",
        "latitude": 18.95,
        "longitude": 72.70,
        "wind_speed": 12.4,
        "wind_direction": 310.0,
        "current_speed": 0.45,
        "current_direction": 140.0,
        "source": "NOAA_GFS_CMEMS",
        "metadata": {},
    })

    # Reconstruct directly
    ctx = reconstruct_investigation_context_from_spill(
        store.tables["spills"][0],
        store.tables["satellite_images"][0],
    )
    assert ctx.investigation_mode == InvestigationMode.LEGACY
    assert ctx.reference_time_source == "legacy_estimated_origin_at"
    assert ctx.acquisition_time_verified is False

    # Retrieve via API endpoints without crashing
    c = TestClient(app)
    with patch("app.api.routes.spill_details.supabase", store), \
         patch("app.api.routes.attribution.supabase", store), \
         patch("app.api.routes.drift.supabase", store):
        r_det = c.get("/api/spills/SP-001")
        r_drift = c.get("/api/spills/SP-001/drift")
        r_attr = c.get("/api/spills/SP-001/attribution")

    assert r_det.status_code == 200
    assert r_drift.status_code == 200
    assert r_attr.status_code == 200
    assert r_det.json()["investigation_mode"] == "legacy"
    assert r_drift.json()["investigation_mode"] == "legacy"
    assert r_attr.json()["investigation_mode"] == "legacy"
    assert r_det.json()["environment"]["status"] == "normal"


def test_repeated_upload_same_image_reuses_satellite_image_record():
    store = InMemorySupabaseStore()
    with patch("app.services.spill_detection_service.supabase", store):
        r1 = detect_spill(NEGATIVE_IMAGE.read_bytes(), "nc-0001-00-000001.jpg", mode="historical")
        r2 = detect_spill(NEGATIVE_IMAGE.read_bytes(), "nc-0001-00-000001.jpg", mode="historical")

    assert len(store.tables["satellite_images"]) == 1
    assert r1["satellite_image_id"] == r2["satellite_image_id"]


def test_metadata_catalog_consistency_and_root_csv_mismatch_detection():
    report = validate_metadata_catalog()
    assert report["valid"] is True
    assert report["total_rows"] == 596
    assert report["duplicate_filenames"] == []
    assert report["invalid_rows"] == []
    assert report["acquisition_mismatches"] == []

    # Verify ambiguous root duplicate was removed and archived in Phase 5
    root_csv = REPO_ROOT / "image_geospatial_metadata.csv"
    backend_csv = REPO_ROOT / "Backend" / "data" / "image_geospatial_metadata.csv"
    assert backend_csv.exists()
    assert not root_csv.exists()


def test_phase3_sql_package_exists_and_contains_required_guards():
    for sql_name in (
        "04_phase2_investigation_provenance_migration.sql",
        "05_phase3_integrity_constraints_and_indexes.sql",
        "06_phase3_data_remediation_review_only.sql",
        "07_phase3_pre_post_verification_queries.sql",
    ):
        p = REPO_ROOT / sql_name
        assert p.exists(), f"Missing {sql_name}"

    cleanup_sql = (REPO_ROOT / "06_phase3_data_remediation_review_only.sql").read_text(encoding="utf-8")
    assert "ai_detections_orphan_archive" in cleanup_sql
    assert "uq_vessel_positions_identity" in cleanup_sql
    assert "fk_ai_detections_satellite_image" in cleanup_sql
    assert "legacy_transposed_geo" in cleanup_sql


def test_atomic_rpc_persist_spill_detection_batch_and_fallback():
    class _AtomicRpcStore(InMemorySupabaseStore):
        def __init__(self, fail_rpc_missing: bool = False):
            super().__init__()
            self.fail_rpc_missing = fail_rpc_missing
            self.rpc_calls = []

        def rpc(self, fn_name: str, params: dict):
            self.rpc_calls.append((fn_name, params))
            store = self

            class _Exec:
                def execute(self_inner):
                    if store.fail_rpc_missing:
                        raise missing_batch_rpc()
                    ai_ins = store.table("ai_detections").insert(params.get("p_ai_rows") or []).execute().data
                    sp_ins = store.table("spills").insert(params.get("p_spill_rows") or []).execute().data
                    return MagicMock(data={"ai_detections": ai_ins, "spills": sp_ins})

            return _Exec()

    # 1. Atomic RPC succeeds
    rpc_store = _AtomicRpcStore(fail_rpc_missing=False)
    with patch("app.services.spill_detection_service.supabase", rpc_store):
        res_ok = detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="demo")
    assert res_ok["persistence_status"] == "complete"
    assert res_ok["persistence_mechanism"] == "atomic_rpc"
    assert len(rpc_store.rpc_calls) == 1
    assert rpc_store.rpc_calls[0][0] == "persist_spill_detection_batch"
    assert len(rpc_store.tables["spills"]) == res_ok["spills_created"]

    # 2. Missing RPC (PGRST202) falls back safely to two-step insert
    fb_store = _AtomicRpcStore(fail_rpc_missing=True)
    with patch("app.services.spill_detection_service.supabase", fb_store):
        res_fb = detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="demo")
    assert res_fb["persistence_status"] == "complete"
    assert res_fb["persistence_mechanism"] == "two_step_compensating_cleanup"
    assert len(fb_store.tables["spills"]) == res_fb["spills_created"]
    assert len(fb_store.rpc_calls) == 1
    assert len(fb_store.tables["ai_detections"]) == len(res_fb["detections"])


@pytest.mark.parametrize("data", [
    None, [], {"unexpected": True}, {"ai_detections": [], "spills": []},
    {"ai_detections": "invalid", "spills": [None]},
], ids=["empty", "wrong-shape", "unexpected-object", "empty-batches", "invalid-batches"])
def test_rpc_response_without_batch_confirmation_never_replays(data):
    store = InMemorySupabaseStore()
    store.rpc = MagicMock(return_value=MagicMock(execute=MagicMock(return_value=MagicMock(data=data))))
    with patch("app.services.spill_detection_service.supabase", store):
        with pytest.raises(PersistenceOutcomeUncertain):
            detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="demo")
    store.rpc.assert_called_once()
    assert not store.tables["ai_detections"]
    assert not store.tables["spills"]


@pytest.mark.parametrize(("code", "message"), [
    ("PGRST202", "Could not find the function public.other_function(p_ai_rows, p_spill_rows) in the schema cache"),
    ("42703", "column does not exist"),
    ("42883", "unrelated function does not exist"),
    ("42501", "permission denied"),
    ("23503", "foreign key violation"),
    ("23505", "unique violation"),
    ("XX000", "unexpected database error"),
])
def test_rpc_database_error_does_not_enable_legacy_inserts(code, message):
    store = InMemorySupabaseStore()
    store.rpc = MagicMock(side_effect=APIError({"code": code, "message": message}))
    with patch("app.services.spill_detection_service.supabase", store):
        with pytest.raises(APIError):
            detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="demo")
    store.rpc.assert_called_once()
    assert not store.tables["ai_detections"]
    assert not store.tables["spills"]


@pytest.mark.parametrize("committed", [False, True], ids=["timeout", "committed-response-lost"])
def test_rpc_transport_failure_does_not_replay(committed):
    store = InMemorySupabaseStore()

    def execute_rpc(name, params):
        if committed:
            store.table("ai_detections").insert(params["p_ai_rows"]).execute()
            store.table("spills").insert(params["p_spill_rows"]).execute()
            raise ReadError("Connection lost after commit")
        raise ReadTimeout("No response received")

    store.rpc = MagicMock(side_effect=execute_rpc)
    with patch("app.services.spill_detection_service.supabase", store):
        with pytest.raises(PersistenceOutcomeUncertain):
            detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="demo")
    store.rpc.assert_called_once()
    submitted = store.rpc.call_args.args[1]
    for table, param in [("spills", "p_spill_rows"), ("ai_detections", "p_ai_rows")]:
        assert len(store.tables[table]) == (len(submitted[param]) if committed else 0)


def test_legacy_transposed_image_superseded_without_mutating_original():
    store = InMemorySupabaseStore()
    legacy_sat_id = "11111111-1111-4111-8111-111111111111"
    store.tables["satellite_images"].append({
        "id": legacy_sat_id,
        "provider": "DARTIS / Copernicus / ESA",
        "satellite": "Sentinel-1A",
        "sensor": "SAR (C-Band Synthetic Aperture Radar)",
        "acquired_at": "2019-04-13T03:42:57+00:00",
        "acquisition_time_verified": False,
        "acquisition_time_source": "legacy_hardcoded_2019_transposed",
        "geo_correction_status": "legacy_transposed_geo",
        "latitude": 35.7863,
        "longitude": 34.4458,
        "local_path": "oc-0001.jpg",
        "metadata": {},
    })

    with patch("app.services.spill_detection_service.supabase", store):
        created = detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="demo")

    # Original legacy row must NOT be reused or have its coordinates overwritten
    assert len(store.tables["satellite_images"]) == 2
    old_row = store.tables["satellite_images"][0]
    new_row = store.tables["satellite_images"][1]
    assert old_row["id"] == legacy_sat_id
    assert old_row["latitude"] == 35.7863 and old_row["longitude"] == 34.4458
    assert created["satellite_image_id"] == new_row["id"]
    assert new_row["geo_correction_status"] == "verified_reprocessed"
    assert 34.0 <= new_row["latitude"] <= 35.0 and 35.0 <= new_row["longitude"] <= 36.5

    # Reconstructing context from a legacy transposed spill attaches explicit geographic warning
    ctx = reconstruct_investigation_context_from_spill(
        {
            "id": "legacy-sp-uuid",
            "spill_code": "SP-LEGACY-GEO",
            "detected_at": "2019-04-13T03:42:57+00:00",
            "geo_correction_status": "legacy_transposed_geo",
            "investigation_lifecycle": "legacy_unverified",
        },
        old_row,
    )
    assert ctx.investigation_mode == InvestigationMode.LEGACY
    assert any("transposed DARTIS coordinates" in w for w in ctx.warnings)
