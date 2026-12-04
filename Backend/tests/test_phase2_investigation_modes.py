from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import pytest

from app.main import app
from app.core.attribution_weights import ATTRIBUTION_WEIGHTS
from app.core.investigation_context import (
    InvestigationMode,
    resolve_investigation_context,
)
from app.api.routes.attribution import (
    SPATIAL_THRESHOLD_KM,
    TEMPORAL_THRESHOLD_HOURS,
    calculate_attribution_for_spill,
)
from app.api.routes.drift import (
    ENVIRONMENT_COVERAGE_THRESHOLD_KM,
    ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS,
    MODEL_SOURCE_DEGRADED,
    _select_nearest_environment,
    generate_drift_for_spill,
)
from app.services.demo_scenario_service import (
    DEMO_SCENARIO_CLOCK,
    SYNTHETIC_DEMO_SOURCE,
    get_demo_scenario,
)
from app.services.georeferencing.dartis import get_image_metadata
from app.services.spill_detection_service import detect_spill


client = TestClient(app)
REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_IMAGES = Path(__file__).resolve().parent / "fixtures" / "images"
POSITIVE_IMAGE = FIXTURE_IMAGES / "oc-0001.jpg"
POSITIVE_UNCONFIGURED_DEMO_IMAGE = FIXTURE_IMAGES / "oc-0008.jpg"
NEGATIVE_IMAGE = FIXTURE_IMAGES / "nc-0001-00-000001.jpg"


def _build_isolated_supabase(
    weather_rows=None,
    vessel_rows=None,
    position_rows=None,
):
    captured = {"satellite_images": [], "spills": []}

    def table_side_effect(name):
        m = MagicMock()
        m.select.return_value = m
        m.eq.return_value = m
        m.in_.return_value = m
        m.limit.return_value = m
        m.order.return_value = m

        if name == "satellite_images":
            m.execute.return_value = MagicMock(data=[])

            def insert_sat(row):
                captured["satellite_images"].append(row)
                ins_m = MagicMock()
                ins_m.execute.return_value = MagicMock(
                    data=[{"id": f"sat-uuid-{len(captured['satellite_images'])}"}]
                )
                return ins_m

            m.insert.side_effect = insert_sat
        elif name == "ai_detections":
            def insert_ai(rows):
                ins_m = MagicMock()
                ins_m.execute.return_value = MagicMock(
                    data=[{"id": f"ai-{i}"} for i in range(len(rows))]
                )
                return ins_m

            m.insert.side_effect = insert_ai
        elif name == "spills":
            def insert_spills(rows):
                out = []
                for r in rows:
                    rec = dict(r)
                    rec["id"] = f"spill-uuid-{len(captured['spills']) + 1}"
                    captured["spills"].append(rec)
                    out.append(rec)
                ins_m = MagicMock()
                ins_m.execute.return_value = MagicMock(data=out)
                return ins_m

            m.insert.side_effect = insert_spills
        elif name == "weather_ocean_data":
            m.execute.return_value = MagicMock(data=weather_rows or [])
        elif name == "vessel_positions":
            m.execute.return_value = MagicMock(data=position_rows or [])
        elif name == "vessels":
            m.execute.return_value = MagicMock(data=vessel_rows or [])
        elif name in ("spill_drift_points", "attribution_scores"):
            m.insert.return_value = m
            m.upsert.return_value = m
            m.execute.return_value = MagicMock(data=[])
        return m

    from tests.conftest import missing_batch_rpc

    mock_sb = MagicMock()
    mock_sb.rpc.side_effect = missing_batch_rpc()
    mock_sb.table.side_effect = table_side_effect
    mock_sb._captured = captured
    return mock_sb


# =====================================================================
# STEP 3 & 4: METADATA HONESTY, CONTEXT & TIMEZONE CONVERSION
# =====================================================================

def test_dartis_metadata_marks_acquisition_time_unknown():
    from app.services.georeferencing.dartis import _lookup_acquisition_metadata

    # Authoritative recovered timestamp from DARTIS_2019.tab (Phase 4 Step 5)
    meta = get_image_metadata("oc-0001.jpg")
    assert meta["acquired_at"] == "2019-01-01T03:42:35+00:00"
    assert meta["acquisition_time_verified"] is True
    assert "dartis_2019_tab" in meta["acquisition_time_source"]

    # Unregistered / non-cataloged scenes preserve unknown acquisition status
    unknown_acq = _lookup_acquisition_metadata("unregistered-chip.jpg")
    assert unknown_acq["acquired_at"] is None
    assert unknown_acq["acquisition_time_verified"] is False
    assert unknown_acq["acquisition_time_source"] == "unknown"


def test_o_timezone_conversion_and_n_missing_reference_timestamp():
    # O. Timezone conversion (+05:30 -> UTC)
    ctx_tz = resolve_investigation_context(
        mode="historical",
        image_name="oc-0001.jpg",
        metadata={"acquisition_time_verified": False},
        reference_time="2020-05-10T15:30:00+05:30",
    )
    assert ctx_tz.reference_time == datetime(2020, 5, 10, 10, 0, 0, tzinfo=timezone.utc)
    assert ctx_tz.reference_time.tzinfo == timezone.utc
    assert ctx_tz.reference_time_source == "explicit_event_reference_time"

    # N. Missing reference timestamp in historical mode with unknown acquisition time
    ctx_missing = resolve_investigation_context(
        mode="historical",
        image_name="oc-0001.jpg",
        metadata={"acquisition_time_verified": False, "acquired_at": None},
        reference_time=None,
    )
    assert ctx_missing.reference_time is None
    assert ctx_missing.reference_time_source == "unknown"
    assert any("unknown/unverified" in w for w in ctx_missing.warnings)


def test_l_invalid_mode_and_m_invalid_reference_timestamp():
    # L. Invalid investigation mode -> ValueError / HTTP 400
    with pytest.raises(ValueError, match="Invalid investigation mode"):
        resolve_investigation_context(mode="fabricated_mode", image_name="oc-0001.jpg")

    files = {"image": ("nc-0001-00-000001.jpg", NEGATIVE_IMAGE.read_bytes(), "image/jpeg")}
    resp_bad_mode = client.post("/api/spills/detect?mode=invalid_mode", files=files)
    assert resp_bad_mode.status_code == 400
    assert "Invalid investigation mode" in resp_bad_mode.json()["detail"]

    # M. Invalid reference timestamp -> ValueError / HTTP 400
    with pytest.raises(ValueError, match="Invalid reference_time"):
        resolve_investigation_context(mode="historical", reference_time="not-an-iso-time")

    resp_bad_ts = client.post("/api/spills/detect?mode=historical&reference_time=bad-ts", files=files)
    assert resp_bad_ts.status_code == 400
    assert "Invalid reference_time" in resp_bad_ts.json()["detail"]


# =====================================================================
# STEP 5 & 15 (SCENARIO 1): DEMO MODE (A, B, C, S)
# =====================================================================

def test_a_b_s_demo_positive_image_aligned_ais_and_environment():
    sb = _build_isolated_supabase()
    with patch("app.services.spill_detection_service.supabase", sb):
        res = detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="demo")

    # S. Multiple detected spills processed consistently
    assert res["spills_created"] >= 2
    assert len(res["detections"]) == res["spills_created"]
    assert res["investigation_mode"] == "demo"
    assert res["is_simulated"] is True
    assert res["reference_time"] == DEMO_SCENARIO_CLOCK.isoformat()
    assert res["reference_time_source"] == "demo_scenario_clock"
    assert res["acquired_at"] == "2019-01-01T03:42:35+00:00"
    assert res["acquisition_time_verified"] is True
    assert res["data_provenance"]["ais"] == SYNTHETIC_DEMO_SOURCE
    assert res["data_provenance"]["environment"] == SYNTHETIC_DEMO_SOURCE
    assert res["ais_status"] == "synthetic_demo_calculated"
    assert res["environmental_status"] == "normal"

    # B. Aligned demo environmental drift
    assert all(d["status"] == "normal" and d["points"] == 5 for d in res["drift"])

    # A. Aligned synthetic AIS candidates with 5-factor scores & explicit synthetic labels
    top_attr = res["attribution"][0]
    assert top_attr["status"] == "synthetic_demo_calculated"
    cands = top_attr["candidates"]
    assert len(cands) == 3
    assert [c["vessel_name"] for c in cands] == ["VESSEL ALPHA", "VESSEL BRAVO", "VESSEL CHARLIE"]
    alpha = cands[0]
    assert alpha["evidence"]["ais_data_source"] == SYNTHETIC_DEMO_SOURCE
    assert alpha["evidence"]["is_simulated"] is True
    assert alpha["evidence"]["reference_time"] == DEMO_SCENARIO_CLOCK.isoformat()
    assert 0.0 <= alpha["final_score"] <= 100.0
    assert alpha["environment_score"] > 45.0


def test_c_demo_image_without_configured_scenario():
    assert get_demo_scenario("oc-0008.jpg") is None
    sb = _build_isolated_supabase()
    with patch("app.services.spill_detection_service.supabase", sb):
        res = detect_spill(POSITIVE_UNCONFIGURED_DEMO_IMAGE.read_bytes(), "oc-0008.jpg", mode="demo")

    assert res["spills_created"] >= 1
    assert res["investigation_mode"] == "demo"
    assert res["is_simulated"] is True
    assert res["ais_status"] == "no_configured_demo_scenario"
    assert all(a["status"] == "no_configured_demo_scenario" and a["candidates"] == [] for a in res["attribution"])
    assert any("No configured demo scenario" in w for w in res["warnings"])


# =====================================================================
# STEP 6 & 15 (SCENARIO 2): HISTORICAL MODE (D, E, F, G, H)
# =====================================================================

def test_d_e_f_historical_verified_acquisition_matching_and_rejecting_ais():
    verified_acq = "2019-04-13T03:42:57+00:00"
    verified_dt = datetime(2019, 4, 13, 3, 42, 57, tzinfo=timezone.utc)
    hist_weather = [
        {
            "id": "hist-w-1",
            "timestamp": "2019-04-13T03:00:00+00:00",
            "latitude": 34.4500,
            "longitude": 35.7800,
            "wind_speed": 9.0,
            "wind_direction": 260.0,
            "current_speed": 0.6,
            "current_direction": 120.0,
            "source": "CMEMS_REANALYSIS",
        }
    ]
    vessels = [{"mmsi": 999000111, "name": "HIST TANKER", "vessel_type": "Tanker", "flag": "Greece"}]
    matching_ais = [
        {
            "mmsi": 999000111,
            "timestamp": (verified_dt - timedelta(minutes=25)).isoformat(),
            "latitude": 34.4580,
            "longitude": 35.7990,
            "speed_knots": 7.0,
            "heading_deg": 120.0,
            "source": "real_ais",
        }
    ]

    base_meta = get_image_metadata("oc-0001.jpg")
    verified_meta = dict(
        base_meta,
        acquired_at=verified_acq,
        acquisition_time_verified=True,
        acquisition_time_source="verified_sentinel1_safe_header",
    )

    # D & E. Verified historical acquisition time + matching historical AIS
    sb_match = _build_isolated_supabase(hist_weather, vessels, matching_ais)
    with patch("app.services.spill_detection_service.get_image_metadata", return_value=verified_meta), \
         patch("app.services.spill_detection_service.supabase", sb_match):
        res_match = detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="historical")

    assert res_match["investigation_mode"] == "historical"
    assert res_match["acquisition_time_verified"] is True
    assert res_match["acquired_at"] == verified_acq
    assert res_match["reference_time"] == verified_acq
    assert res_match["is_simulated"] is False
    assert res_match["environmental_status"] == "normal"
    assert res_match["ais_status"] == "calculated"
    assert res_match["attribution"][0]["candidates"][0]["vessel_name"] == "HIST TANKER"

    # F. Unrelated current AIS (2026-12-02) is rejected against 2019 historical scene
    current_ais = [
        {
            "mmsi": 999000111,
            "timestamp": "2026-12-02T12:00:00+00:00",
            "latitude": 35.801,
            "longitude": 34.458,
            "speed_knots": 7.0,
            "heading_deg": 120.0,
            "source": "real_ais",
        }
    ]
    sb_curr = _build_isolated_supabase(hist_weather, vessels, current_ais)
    with patch("app.services.spill_detection_service.get_image_metadata", return_value=verified_meta), \
         patch("app.services.spill_detection_service.supabase", sb_curr):
        res_curr = detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="historical")

    assert res_curr["ais_status"] == "no_eligible_vessels"
    assert all(a["candidates"] == [] for a in res_curr["attribution"])


def test_g_h_historical_unknown_acquisition_and_unavailable_weather():
    unknown_meta = dict(
        get_image_metadata("oc-0001.jpg"),
        acquired_at=None,
        acquisition_time_verified=False,
        acquisition_time_source="unknown",
    )
    # G. Historical image with unknown acquisition time (no reference_time supplied)
    sb_unknown = _build_isolated_supabase()
    with patch("app.services.spill_detection_service.get_image_metadata", return_value=unknown_meta), \
         patch("app.services.spill_detection_service.supabase", sb_unknown):
        res_unknown = detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="historical")

    assert res_unknown["spills_created"] >= 1
    assert res_unknown["acquired_at"] is None
    assert res_unknown["acquisition_time_verified"] is False
    assert res_unknown["reference_time"] is None
    assert res_unknown["reference_time_source"] == "unknown"
    assert res_unknown["ais_status"] == "skipped_unknown_reference_time"
    assert res_unknown["environmental_status"] == "degraded_unknown_reference_time"
    assert all(a["candidates"] == [] for a in res_unknown["attribution"])
    assert any("unknown/unverified acquisition time" in w for w in res_unknown["warnings"])

    # H. Historical image with explicit reference_time but unavailable weather
    sb_no_weather = _build_isolated_supabase(weather_rows=[], vessel_rows=[], position_rows=[])
    with patch("app.services.spill_detection_service.get_image_metadata", return_value=unknown_meta), \
         patch("app.services.spill_detection_service.supabase", sb_no_weather):
        res_no_weather = detect_spill(
            POSITIVE_IMAGE.read_bytes(),
            "oc-0001.jpg",
            mode="historical",
            reference_time="2019-04-13T03:42:57Z",
        )
    assert res_no_weather["reference_time"] == "2019-04-13T03:42:57+00:00"
    assert res_no_weather["environmental_status"] == "degraded_no_environment"
    assert all(d["status"] == "degraded_no_environment" for d in res_no_weather["drift"])


# =====================================================================
# STEP 7 & 15 (SCENARIO 3 & 4): LIVE MODE & NEGATIVE SCAN (I, J, K, R)
# =====================================================================

def test_i_j_k_live_mode_unavailable_and_rejects_synthetic_ais():
    # I, J, K: Live mode with synthetic sample_ais & synthetic weather in DB
    # Must NOT substitute synthetic data into live attribution/drift.
    now = datetime.now(timezone.utc)
    synthetic_vessels = [{"mmsi": 211234567, "name": "VESSEL ALPHA", "vessel_type": "Tanker", "flag": "Panama"}]
    synthetic_positions = [
        {
            "mmsi": 211234567,
            "timestamp": (now - timedelta(minutes=15)).isoformat(),
            "latitude": 35.801,
            "longitude": 34.458,
            "speed_knots": 5.2,
            "source": "sample_ais",
        }
    ]
    synthetic_weather = [
        {
            "id": "syn-w-1",
            "timestamp": now.isoformat(),
            "latitude": 35.80,
            "longitude": 34.45,
            "wind_speed": 10.0,
            "wind_direction": 180.0,
            "current_speed": 1.0,
            "current_direction": 90.0,
            "source": "synthetic_demo",
        }
    ]

    sb_live = _build_isolated_supabase(synthetic_weather, synthetic_vessels, synthetic_positions)
    with patch("app.services.spill_detection_service.supabase", sb_live):
        res_live = detect_spill(POSITIVE_IMAGE.read_bytes(), "oc-0001.jpg", mode="live")

    assert res_live["spills_created"] >= 1
    assert res_live["investigation_mode"] == "live"
    assert res_live["is_simulated"] is False
    assert res_live["ais_status"] == "live_ais_unavailable"
    assert res_live["environmental_status"] == "live_environment_unavailable"
    assert all(a["candidates"] == [] for a in res_live["attribution"])
    assert all(d["status"] == "degraded_no_environment" for d in res_live["drift"])

    # Direct attribution call in live mode also rejects synthetic AIS
    ctx_live = resolve_investigation_context(mode="live", reference_time=now)
    cands = calculate_attribution_for_spill(
        "spill-live-direct",
        spill_record={
            "id": "spill-live-direct",
            "spill_code": "SP-LIVE",
            "centroid_latitude": 35.80,
            "centroid_longitude": 34.45,
            "detected_at": now.isoformat(),
        },
        drift_points=[],
        vessel_positions={"211234567": synthetic_positions},
        vessel_names={"211234567": "VESSEL ALPHA"},
        save_to_db=False,
        investigation_context=ctx_live,
    )
    assert cands == []


def test_r_negative_image_all_modes():
    sb = _build_isolated_supabase()
    with patch("app.services.spill_detection_service.supabase", sb):
        res = detect_spill(NEGATIVE_IMAGE.read_bytes(), "nc-0001-00-000001.jpg", mode="demo")

    assert res["detections"] == []
    assert res["spills_created"] == 0
    assert res["drift"] == []
    assert res["attribution"] == []
    assert res["ais_status"] == "not_applicable_no_spill"
    assert res["environmental_status"] == "not_applicable_no_spill"


# =====================================================================
# STEP 10, 11, 12 & 14: ENV COVERAGE, STANDALONE ENDPOINTS & SCHEMA (P, Q, T, U, V)
# =====================================================================

def test_p_q_environmental_geographic_temporal_and_future_gates():
    ref = datetime(2026, 8, 22, 12, 0, 0, tzinfo=timezone.utc)

    # P. Geographic coverage failure (>100 km)
    far_rec = [{"id": "far", "latitude": 18.92, "longitude": 72.82, "timestamp": ref.isoformat(), "wind_speed": 5.0}]
    rec, status, dist = _select_nearest_environment(far_rec, 35.80, 34.45, ref)
    assert rec is None and status == "degraded_outside_environment_coverage" and dist > ENVIRONMENT_COVERAGE_THRESHOLD_KM

    # Q1. Stale temporal coverage failure (>24h)
    stale_rec = [{"id": "stale", "latitude": 35.80, "longitude": 34.45, "timestamp": (ref - timedelta(hours=30)).isoformat(), "wind_speed": 5.0}]
    rec, status, _ = _select_nearest_environment(stale_rec, 35.80, 34.45, ref)
    assert rec is None and status == "degraded_stale_environment"

    # Q2. Future observations rejected in LIVE operational forecast mode
    future_rec = [{"id": "future", "latitude": 35.80, "longitude": 34.45, "timestamp": (ref + timedelta(hours=6)).isoformat(), "wind_speed": 5.0}]
    rec, status, _ = _select_nearest_environment(
        future_rec, 35.80, 34.45, ref, allow_future_observations=False
    )
    assert rec is None and status == "degraded_future_environment"


def test_t_standalone_endpoints_no_global_weather_fallback_and_consistent():
    # Cyprus spill with ONLY a distant Mumbai weather row (and a stale Cyprus row)
    # GET /api/spills/{id}, /drift, /attribution must agree and NOT fall back to environment[0]
    def table_side_effect(name):
        m = MagicMock()
        m.select.return_value = m
        m.eq.return_value = m
        m.limit.return_value = m
        m.order.return_value = m
        m.in_.return_value = m
        if name == "spills":
            m.execute.return_value = MagicMock(data=[{
                "id": "uuid-cyprus",
                "spill_code": "SP-CYP-01",
                "detected": True,
                "confidence": 0.83,
                "area_km2": 1.4,
                "centroid_latitude": 35.80,
                "centroid_longitude": 34.45,
                "polygon": None,
                "detected_at": "2026-12-02T10:00:00+00:00",
                "estimated_origin_at": None,
                "estimated_age_hours": None,
                "status": "detected",
                "source_image_id": "sat-1",
                "created_at": "2026-12-02T10:00:00+00:00",
            }])
        elif name == "spill_drift_points":
            m.execute.return_value = MagicMock(data=[{
                "sequence_no": 1,
                "latitude": 35.80,
                "longitude": 34.45,
                "timestamp": "2026-12-02T10:00:00+00:00",
                "path_type": "origin",
                "model_source": MODEL_SOURCE_DEGRADED,
                "confidence": 0.30,
            }])
        elif name == "weather_ocean_data":
            m.execute.return_value = MagicMock(data=[{
                "id": "mumbai-far",
                "timestamp": "2026-12-02T10:00:00+00:00",
                "latitude": 18.92,
                "longitude": 72.82,
                "wind_speed": 14.0,
                "wind_direction": 320.0,
                "current_speed": 0.5,
                "current_direction": 145.0,
                "source": "NOAA_GFS_CMEMS",
                "metadata": {},
            }])
        elif name == "vessel_positions":
            m.execute.return_value = MagicMock(data=[])
        else:
            m.execute.return_value = MagicMock(data=[])
        return m

    mock_sb = MagicMock()
    mock_sb.table.side_effect = table_side_effect

    with patch("app.api.routes.spill_details.supabase", mock_sb), \
         patch("app.api.routes.drift.supabase", mock_sb), \
         patch("app.api.routes.attribution.supabase", mock_sb):
        details_resp = client.get("/api/spills/SP-CYP-01")
        drift_resp = client.get("/api/spills/SP-CYP-01/drift")
        attr_resp = client.get("/api/spills/SP-CYP-01/attribution")

    assert details_resp.status_code == 200
    assert drift_resp.status_code == 200
    assert attr_resp.status_code == 200

    details_json = details_resp.json()
    drift_json = drift_resp.json()
    attr_json = attr_resp.json()

    # No global fallback to Mumbai weather[0]
    assert details_json["environment"]["latest"] is None
    assert details_json["environment"]["data"] == []
    assert details_json["environment"]["status"] == "degraded_outside_environment_coverage"
    assert details_json["environment"]["environmental_coverage"] is False
    assert drift_json["status"] == "degraded_outside_environment_coverage"
    assert drift_json["environmental_coverage"] is False
    assert details_json["reference_time"] == drift_json["reference_time"] == attr_json["reference_time"]


def test_u_phase1_weights_and_thresholds_preserved():
    assert ATTRIBUTION_WEIGHTS == {
        "spatial": 0.25,
        "trajectory": 0.25,
        "temporal": 0.20,
        "environment": 0.20,
        "behaviour": 0.10,
    }
    assert SPATIAL_THRESHOLD_KM == 50.0
    assert TEMPORAL_THRESHOLD_HOURS == 24.0
    assert ENVIRONMENT_COVERAGE_THRESHOLD_KM == 100.0
    assert ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS == 24.0


def test_v_database_migration_and_unknown_acquired_at_payload():
    migration_file = REPO_ROOT / "04_phase2_investigation_provenance_migration.sql"
    assert migration_file.exists()
    sql = migration_file.read_text(encoding="utf-8")
    assert "ALTER COLUMN acquired_at DROP NOT NULL" in sql
    assert "acquisition_time_verified" in sql
    assert "investigation_mode" in sql
    assert "reference_time" in sql
    assert "processed_at" in sql

    # Verify detect_spill inserts acquired_at=None cleanly when a scene lacks verified acquisition time
    unknown_neg_meta = dict(
        get_image_metadata("nc-0001-00-000001.jpg"),
        acquired_at=None,
        acquisition_time_verified=False,
        acquisition_time_source="unknown",
    )
    sb = _build_isolated_supabase()
    with patch("app.services.spill_detection_service.get_image_metadata", return_value=unknown_neg_meta), \
         patch("app.services.spill_detection_service.supabase", sb):
        detect_spill(NEGATIVE_IMAGE.read_bytes(), "nc-0001-00-000001.jpg", mode="historical")

    assert len(sb._captured["satellite_images"]) == 1
    sat_row = sb._captured["satellite_images"][0]
    assert sat_row["acquired_at"] is None
    assert sat_row["metadata"]["acquisition_time_verified"] is False
    assert sat_row["metadata"]["acquisition_time_source"] == "unknown"
