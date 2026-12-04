from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
import json

import pytest

from app.core.attribution_weights import (
    ATTRIBUTION_WEIGHTS,
    ENVIRONMENT_COMPONENT_WEIGHTS,
)
from app.api.routes.attribution import (
    SPATIAL_THRESHOLD_KM,
    TEMPORAL_THRESHOLD_HOURS,
    calculate_environment_score,
    calculate_attribution_for_spill,
)
from app.api.routes.drift import (
    ENVIRONMENT_COVERAGE_THRESHOLD_KM,
    ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS,
    MODEL_SOURCE,
    MODEL_SOURCE_DEGRADED,
    _select_nearest_environment,
    calculate_drift_step,
    generate_drift_for_spill,
)
from app.services.spill_detection_service import detect_spill


REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_IMAGES = Path(__file__).resolve().parent / "fixtures" / "images"
POSITIVE_IMAGE = FIXTURE_IMAGES / "oc-0001.jpg"
NEGATIVE_IMAGE = FIXTURE_IMAGES / "nc-0001-00-000001.jpg"


def _make_spill_record(ref_time: datetime, lat: float = 35.799531, lon: float = 34.457388):
    return {
        "id": "spill-phase1-test-uuid",
        "spill_code": "SP-TEST-001",
        "centroid_latitude": lat,
        "centroid_longitude": lon,
        "detected_at": ref_time.isoformat(),
        "estimated_origin_at": None,
    }


def _make_drift_points(ref_time: datetime, lat: float = 35.799531, lon: float = 34.457388):
    return [
        {
            "latitude": lat,
            "longitude": lon,
            "timestamp": ref_time.isoformat(),
            "path_type": "origin",
        },
        {
            "latitude": lat + 0.005,
            "longitude": lon + 0.012,
            "timestamp": (ref_time + timedelta(hours=3)).isoformat(),
            "path_type": "predicted",
        },
    ]


# =====================================================================
# STEP 3: ENVIRONMENT SCORING NORMALIZATION & WEIGHT SEPARATION
# =====================================================================

def test_attribution_and_environment_weights_separation():
    assert ATTRIBUTION_WEIGHTS == {
        "spatial": 0.25,
        "trajectory": 0.25,
        "temporal": 0.20,
        "environment": 0.20,
        "behaviour": 0.10,
    }
    assert sum(ATTRIBUTION_WEIGHTS.values()) == pytest.approx(1.0)
    assert ENVIRONMENT_COMPONENT_WEIGHTS == {"spatial": 0.70, "temporal": 0.30}
    assert sum(ENVIRONMENT_COMPONENT_WEIGHTS.values()) == pytest.approx(1.0)


def test_environment_scoring_bounds_and_intermediate_values():
    t0 = datetime(2026, 8, 22, 12, 0, 0, tzinfo=timezone.utc)
    drift_points = [{"latitude": 10.0, "longitude": 20.0, "timestamp": t0.isoformat()}]

    # Exact match -> 100.0 (not capped at 45.0)
    assert calculate_environment_score(
        {"latitude": 10.0, "longitude": 20.0, "timestamp": t0.isoformat()},
        drift_points,
    ) == 100.0

    # Zero spatial & zero temporal compatibility -> 0.0
    assert calculate_environment_score(
        {"latitude": 11.0, "longitude": 20.0, "timestamp": (t0 + timedelta(hours=30)).isoformat()},
        drift_points,
    ) == 0.0

    # Pure temporal half-window (distance=0 km => spatial=100, dt=12h => temporal=50): 0.70*100 + 0.30*50 = 85.0
    assert calculate_environment_score(
        {"latitude": 10.0, "longitude": 20.0, "timestamp": (t0 + timedelta(hours=12)).isoformat()},
        drift_points,
    ) == pytest.approx(85.0, abs=0.1)

    # Pure spatial half-window (distance~25 km => spatial~50, dt=0h => temporal=100): 0.70*50 + 0.30*100 = 65.0
    # 25 km north at equator/10N is ~0.2248 deg lat
    score_half_space = calculate_environment_score(
        {"latitude": 10.22483, "longitude": 20.0, "timestamp": t0.isoformat()},
        drift_points,
    )
    assert score_half_space == pytest.approx(65.0, abs=0.5)

    # Half spatial + half temporal => 50.0
    score_half_both = calculate_environment_score(
        {"latitude": 10.22483, "longitude": 20.0, "timestamp": (t0 + timedelta(hours=12)).isoformat()},
        drift_points,
    )
    assert score_half_both == pytest.approx(50.0, abs=0.5)


def test_final_score_formula_and_bounds():
    ref = datetime(2026, 8, 22, 12, 0, 0, tzinfo=timezone.utc)
    spill = _make_spill_record(ref, lat=10.0, lon=20.0)
    drift = [{"latitude": 10.0, "longitude": 20.0, "timestamp": ref.isoformat(), "path_type": "origin"}]
    vessels = {
        "211234567": [
            {
                "mmsi": 211234567,
                "latitude": 10.0,
                "longitude": 20.0,
                "timestamp": ref.isoformat(),
                "speed_knots": 10.0,
            }
        ]
    }
    names = {"211234567": "VESSEL EXACT"}
    cands = calculate_attribution_for_spill(
        spill["id"],
        spill_record=spill,
        drift_points=drift,
        vessel_positions=vessels,
        vessel_names=names,
        save_to_db=False,
    )
    assert len(cands) == 1
    c = cands[0]
    assert c["spatial_score"] == 100.0
    assert c["temporal_score"] == 100.0
    assert c["trajectory_score"] == 100.0
    assert c["behaviour_score"] == 80.0
    assert c["environment_score"] == 100.0
    expected_final = round(
        0.25 * 100.0 + 0.20 * 100.0 + 0.25 * 100.0 + 0.10 * 80.0 + 0.20 * 100.0, 1
    )
    assert c["final_score"] == expected_final == 98.0
    assert 0.0 <= c["final_score"] <= 100.0


# =====================================================================
# STEP 6: ATTRIBUTION ELIGIBILITY & EDGE CASES (12 SCENARIOS)
# =====================================================================

def test_attribution_eligibility_thresholds_verified():
    assert SPATIAL_THRESHOLD_KM == 50.0
    assert TEMPORAL_THRESHOLD_HOURS == 24.0


def test_attribution_12_scenarios():
    ref = datetime(2026, 8, 22, 12, 0, 0, tzinfo=timezone.utc)
    spill = _make_spill_record(ref, lat=35.80, lon=34.45)
    drift = _make_drift_points(ref, lat=35.80, lon=34.45)
    results = {}

    # 1. Nearby vessel within temporal window
    c1 = calculate_attribution_for_spill(
        spill["id"],
        spill_record=spill,
        drift_points=drift,
        vessel_positions={"100000001": [{"mmsi": 100000001, "latitude": 35.81, "longitude": 34.46, "timestamp": (ref - timedelta(hours=1)).isoformat(), "speed_knots": 10.0}]},
        vessel_names={"100000001": "NEAR_IN_TIME"},
        save_to_db=False,
    )
    assert len(c1) == 1 and c1[0]["rank"] == 1
    results["1_nearby_in_window"] = {"count": len(c1), "top": c1[0]["vessel_name"]}

    # 2. Nearby vessel outside temporal window (high behaviour speed cannot bypass)
    c2 = calculate_attribution_for_spill(
        spill["id"],
        spill_record=spill,
        drift_points=drift,
        vessel_positions={"100000002": [{"mmsi": 100000002, "latitude": 35.80, "longitude": 34.45, "timestamp": (ref - timedelta(hours=25)).isoformat(), "speed_knots": 10.0}]},
        vessel_names={"100000002": "NEAR_OUT_TIME"},
        save_to_db=False,
    )
    assert c2 == []
    results["2_nearby_out_window"] = {"count": len(c2)}

    # 3. Distant vessel within temporal window (>50km, high behaviour speed cannot bypass)
    c3 = calculate_attribution_for_spill(
        spill["id"],
        spill_record=spill,
        drift_points=drift,
        vessel_positions={"100000003": [{"mmsi": 100000003, "latitude": 36.40, "longitude": 34.45, "timestamp": ref.isoformat(), "speed_knots": 10.0}]},
        vessel_names={"100000003": "FAR_IN_TIME"},
        save_to_db=False,
    )
    assert c3 == []
    results["3_distant_in_window"] = {"count": len(c3)}

    # 4. Distant vessel outside temporal window
    c4 = calculate_attribution_for_spill(
        spill["id"],
        spill_record=spill,
        drift_points=drift,
        vessel_positions={"100000004": [{"mmsi": 100000004, "latitude": 34.65, "longitude": 33.05, "timestamp": (ref - timedelta(hours=48)).isoformat(), "speed_knots": 10.0}]},
        vessel_names={"100000004": "FAR_OUT_TIME"},
        save_to_db=False,
    )
    assert c4 == []
    results["4_distant_out_window"] = {"count": len(c4)}

    # 5. No AIS data
    c5 = calculate_attribution_for_spill(
        spill["id"],
        spill_record=spill,
        drift_points=drift,
        vessel_positions={},
        vessel_names={},
        save_to_db=False,
    )
    assert c5 == []
    results["5_no_ais"] = {"count": len(c5)}

    # 6. Multiple eligible vessels (ranked 1, 2)
    c6 = calculate_attribution_for_spill(
        spill["id"],
        spill_record=spill,
        drift_points=drift,
        vessel_positions={
            "100000011": [{"mmsi": 100000011, "latitude": 35.801, "longitude": 34.451, "timestamp": ref.isoformat(), "speed_knots": 8.0}],
            "100000012": [{"mmsi": 100000012, "latitude": 35.95, "longitude": 34.45, "timestamp": (ref - timedelta(hours=3)).isoformat(), "speed_knots": 12.0}],
        },
        vessel_names={"100000011": "CLOSER", "100000012": "FURTHER"},
        save_to_db=False,
    )
    assert [c["vessel_name"] for c in c6] == ["CLOSER", "FURTHER"]
    assert [c["rank"] for c in c6] == [1, 2]
    results["6_multiple_eligible"] = {"count": len(c6), "order": [c["vessel_name"] for c in c6]}

    # 7. Missing AIS coordinates
    c7 = calculate_attribution_for_spill(
        spill["id"],
        spill_record=spill,
        drift_points=drift,
        vessel_positions={"100000007": [{"mmsi": 100000007, "latitude": None, "longitude": None, "timestamp": ref.isoformat(), "speed_knots": 10.0}]},
        vessel_names={"100000007": "MISSING_COORDS"},
        save_to_db=False,
    )
    assert c7 == []
    results["7_missing_coords"] = {"count": len(c7)}

    # 8. Invalid AIS timestamp
    c8 = calculate_attribution_for_spill(
        spill["id"],
        spill_record=spill,
        drift_points=drift,
        vessel_positions={"100000008": [{"mmsi": 100000008, "latitude": 35.80, "longitude": 34.45, "timestamp": "not-a-timestamp", "speed_knots": 10.0}]},
        vessel_names={"100000008": "BAD_TS"},
        save_to_db=False,
    )
    assert c8 == []
    results["8_invalid_timestamp"] = {"count": len(c8)}

    # 9. Historical SAR image with matching historical AIS (2019-04-13)
    hist_time = datetime(2019, 4, 13, 3, 42, 57, tzinfo=timezone.utc)
    hist_spill = _make_spill_record(hist_time, lat=35.80, lon=34.45)
    hist_drift = _make_drift_points(hist_time, lat=35.80, lon=34.45)
    c9 = calculate_attribution_for_spill(
        hist_spill["id"],
        spill_record=hist_spill,
        drift_points=hist_drift,
        vessel_positions={"100000009": [{"mmsi": 100000009, "latitude": 35.802, "longitude": 34.452, "timestamp": (hist_time - timedelta(minutes=30)).isoformat(), "speed_knots": 6.0}]},
        vessel_names={"100000009": "HIST_VESSEL"},
        save_to_db=False,
    )
    assert len(c9) == 1 and c9[0]["vessel_name"] == "HIST_VESSEL"
    results["9_historical_match"] = {"count": len(c9), "top": c9[0]["vessel_name"]}

    # 10. Historical SAR image with unrelated current AIS (2026-12-02)
    cur_time = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
    c10 = calculate_attribution_for_spill(
        hist_spill["id"],
        spill_record=hist_spill,
        drift_points=hist_drift,
        vessel_positions={"100000010": [{"mmsi": 100000010, "latitude": 35.80, "longitude": 34.45, "timestamp": cur_time.isoformat(), "speed_knots": 6.0}]},
        vessel_names={"100000010": "CURRENT_VESSEL"},
        save_to_db=False,
    )
    assert c10 == []
    results["10_historical_vs_current"] = {"count": len(c10)}

    # 11. Synthetic demo scenario with aligned timestamps (oc-0001 Cyprus corridor)
    demo_cands = calculate_attribution_for_spill(
        spill["id"],
        spill_record=spill,
        drift_points=drift,
        vessel_positions={
            "211234567": [{"mmsi": 211234567, "timestamp": (ref - timedelta(minutes=30)).isoformat(), "latitude": 35.8010, "longitude": 34.4580, "speed_knots": 5.2}],
            "355987654": [{"mmsi": 355987654, "timestamp": (ref - timedelta(minutes=60)).isoformat(), "latitude": 35.9300, "longitude": 34.4800, "speed_knots": 16.5}],
            "412876543": [{"mmsi": 412876543, "timestamp": (ref - timedelta(minutes=180)).isoformat(), "latitude": 35.5500, "longitude": 34.4200, "speed_knots": 11.2}],
            "538009876": [{"mmsi": 538009876, "timestamp": (ref - timedelta(minutes=120)).isoformat(), "latitude": 34.6500, "longitude": 33.0500, "speed_knots": 2.1}],
        },
        vessel_names={
            "211234567": "VESSEL ALPHA",
            "355987654": "VESSEL BRAVO",
            "412876543": "VESSEL CHARLIE",
            "538009876": "VESSEL DELTA",
        },
        save_to_db=False,
    )
    assert [c["vessel_name"] for c in demo_cands] == ["VESSEL ALPHA", "VESSEL BRAVO", "VESSEL CHARLIE"]
    results["11_synthetic_demo_aligned"] = {"count": len(demo_cands), "top": demo_cands[0]["vessel_name"]}

    # 12. Missing verified satellite/spill timestamp -> explicit ValueError, no datetime.now fallback
    missing_ts_spill = {
        "id": "spill-no-ts",
        "spill_code": "SP-NO-TS",
        "centroid_latitude": 35.80,
        "centroid_longitude": 34.45,
        "detected_at": None,
        "estimated_origin_at": None,
    }
    with pytest.raises(ValueError, match="no usable timestamp"):
        calculate_attribution_for_spill(
            "spill-no-ts",
            spill_record=missing_ts_spill,
            drift_points=[],
            vessel_positions={"100000001": [{"mmsi": 100000001, "latitude": 35.80, "longitude": 34.45, "timestamp": ref.isoformat()}]},
            vessel_names={"100000001": "V1"},
            save_to_db=False,
        )
    results["12_missing_spill_timestamp"] = {"raised": "ValueError"}
    assert len(results) == 12


# =====================================================================
# STEP 7: ENVIRONMENTAL FRESHNESS & INVALID RECORD HANDLING (A-F)
# =====================================================================

def test_environmental_freshness_scenarios_a_through_f():
    assert ENVIRONMENT_COVERAGE_THRESHOLD_KM == 100.0
    assert ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS == 24.0

    ref = datetime(2026, 8, 22, 12, 0, 0, tzinfo=timezone.utc)

    # A. Nearby and temporally relevant weather
    fresh_rec = {
        "id": "env-fresh",
        "latitude": 35.80,
        "longitude": 34.45,
        "timestamp": (ref - timedelta(hours=2)).isoformat(),
        "wind_speed": 10.0,
        "wind_direction": 180.0,
        "current_speed": 1.2,
        "current_direction": 90.0,
    }
    rec, status, dist = _select_nearest_environment([fresh_rec], 35.81, 34.46, ref)
    assert status == "normal" and rec is not None and dist < 100.0

    # B. Nearby but stale weather -> degraded_stale_environment, stationary fallback
    stale_rec = {
        "id": "env-stale",
        "latitude": 35.80,
        "longitude": 34.45,
        "timestamp": "2020-01-01T00:00:00+00:00",
        "wind_speed": 12.0,
        "wind_direction": 90.0,
        "current_speed": 1.5,
        "current_direction": 45.0,
    }
    rec, status, dist = _select_nearest_environment([stale_rec], 35.80, 34.45, ref)
    assert rec is None
    assert status == "degraded_stale_environment"
    assert dist == pytest.approx(0.0, abs=0.01)

    pts, drift_status, details = generate_drift_for_spill(
        "spill-stale",
        spill_record=_make_spill_record(ref, 35.80, 34.45),
        is_new_spill=True,
        environment_records=[stale_rec],
        save_to_db=False,
        return_details=True,
    )
    assert drift_status == "degraded_stale_environment"
    assert details["status"] == "degraded_stale_environment"
    assert all(p["model_source"] == MODEL_SOURCE_DEGRADED and p["confidence"] == 0.30 for p in pts)

    # C. Distant weather (>100 km)
    distant_rec = {
        "id": "env-far",
        "latitude": 18.92,
        "longitude": 72.82,
        "timestamp": ref.isoformat(),
        "wind_speed": 10.0,
        "wind_direction": 180.0,
        "current_speed": 1.0,
        "current_direction": 90.0,
    }
    rec, status, dist = _select_nearest_environment([distant_rec], 35.80, 34.45, ref)
    assert rec is None and status == "degraded_outside_environment_coverage" and dist > 100.0

    # D. No weather records
    rec, status, dist = _select_nearest_environment([], 35.80, 34.45, ref)
    assert rec is None and status == "degraded_no_environment" and dist is None

    # E. Invalid weather records (bad string values / missing all velocity fields)
    invalid_records = [
        {"id": "bad-1", "latitude": 35.80, "longitude": 34.45, "timestamp": "bad-ts", "wind_speed": 10.0},
        {"id": "bad-2", "latitude": 35.80, "longitude": 34.45, "timestamp": ref.isoformat(), "wind_speed": "N/A", "current_speed": 1.0},
        {"id": "bad-3", "latitude": 999.0, "longitude": 34.45, "timestamp": ref.isoformat(), "wind_speed": 5.0},
    ]
    rec, status, dist = _select_nearest_environment(invalid_records, 35.80, 34.45, ref)
    assert rec is None and status == "degraded_invalid_environment"

    # Also ensure missing velocity values (wind_speed=None, current_speed=None) are NOT treated as calm 0.0 normal drift
    null_velocity_rec = {
        "id": "null-vel",
        "latitude": 35.80,
        "longitude": 34.45,
        "timestamp": ref.isoformat(),
        "wind_speed": None,
        "wind_direction": None,
        "current_speed": None,
        "current_direction": None,
    }
    lat, lon, env, conf = calculate_drift_step(
        35.80, 34.45, ref, 3.0, environment_records=[null_velocity_rec]
    )
    assert (lat, lon, env, conf) == (35.80, 34.45, None, 0.30)

    pts_null, status_null, _ = generate_drift_for_spill(
        "spill-null-vel",
        spill_record=_make_spill_record(ref, 35.80, 34.45),
        is_new_spill=True,
        environment_records=[null_velocity_rec],
        save_to_db=False,
        return_details=True,
    )
    assert status_null == "degraded_invalid_environment"
    assert all(p["model_source"] == MODEL_SOURCE_DEGRADED for p in pts_null)

    # F. Valid historical weather for a historical event
    hist_ref = datetime(2019, 4, 13, 3, 42, 57, tzinfo=timezone.utc)
    hist_env = {
        "id": "env-hist",
        "latitude": 35.80,
        "longitude": 34.45,
        "timestamp": "2019-04-13T03:00:00+00:00",
        "wind_speed": 8.0,
        "wind_direction": 270.0,
        "current_speed": 0.6,
        "current_direction": 120.0,
    }
    rec, status, dist = _select_nearest_environment([hist_env], 35.80, 34.45, hist_ref)
    assert status == "normal" and rec is not None and rec["id"] == "env-hist"


# =====================================================================
# STEP 8: ISOLATED END-TO-END PIPELINE VERIFICATION (POSITIVE / STALE / NEGATIVE)
# =====================================================================

def _build_mock_supabase(weather_rows, vessel_rows, position_rows):
    inserted_spill_counter = {"n": 0}

    def table_side_effect(name):
        m = MagicMock()
        m.select.return_value = m
        m.eq.return_value = m
        m.in_.return_value = m
        m.limit.return_value = m
        m.order.return_value = m

        if name == "satellite_images":
            m.execute.return_value = MagicMock(data=[{"id": "sat-uuid-isolated"}])
        elif name == "ai_detections":
            def insert_ai(rows):
                m.execute.return_value = MagicMock(data=[{"id": f"ai-{i}"} for i in range(len(rows))])
                return m
            m.insert.side_effect = insert_ai
        elif name == "spills":
            def insert_spills(rows):
                out = []
                for r in rows:
                    inserted_spill_counter["n"] += 1
                    rec = dict(r)
                    rec["id"] = f"spill-uuid-{inserted_spill_counter['n']}"
                    out.append(rec)
                m.execute.return_value = MagicMock(data=out)
                return m
            m.insert.side_effect = insert_spills
        elif name == "weather_ocean_data":
            m.execute.return_value = MagicMock(data=weather_rows)
        elif name == "vessel_positions":
            m.execute.return_value = MagicMock(data=position_rows)
        elif name == "vessels":
            m.execute.return_value = MagicMock(data=vessel_rows)
        elif name == "spill_drift_points":
            m.insert.return_value = m
            m.execute.return_value = MagicMock(data=[])
        elif name == "attribution_scores":
            m.upsert.return_value = m
            m.execute.return_value = MagicMock(data=[])
        return m

    from tests.conftest import missing_batch_rpc

    mock_sb = MagicMock()
    mock_sb.rpc.side_effect = missing_batch_rpc()
    mock_sb.table.side_effect = table_side_effect
    return mock_sb


def test_isolated_e2e_positive_aligned_demo_vs_stale_ais_and_negative():
    assert POSITIVE_IMAGE.exists(), f"Missing {POSITIVE_IMAGE}"
    assert NEGATIVE_IMAGE.exists(), f"Missing {NEGATIVE_IMAGE}"

    now = datetime(2019, 1, 1, 3, 42, 35, tzinfo=timezone.utc)
    vessels = [
        {"mmsi": 211234567, "name": "VESSEL ALPHA", "vessel_type": "Tanker - Crude Oil", "flag": "Panama"},
        {"mmsi": 355987654, "name": "VESSEL BRAVO", "vessel_type": "Cargo - Container", "flag": "Liberia"},
        {"mmsi": 412876543, "name": "VESSEL CHARLIE", "vessel_type": "Bulk Carrier", "flag": "Marshall Islands"},
        {"mmsi": 538009876, "name": "VESSEL DELTA", "vessel_type": "Tug / Offshore Support", "flag": "Cyprus"},
    ]
    aligned_positions = [
        {"mmsi": 211234567, "timestamp": (now - timedelta(minutes=30)).isoformat(), "latitude": 34.4580, "longitude": 35.7990, "speed_knots": 5.2, "heading_deg": 135.0},
        {"mmsi": 355987654, "timestamp": (now - timedelta(minutes=60)).isoformat(), "latitude": 34.5750, "longitude": 35.7200, "speed_knots": 16.5, "heading_deg": 100.0},
        {"mmsi": 412876543, "timestamp": (now - timedelta(minutes=180)).isoformat(), "latitude": 34.3300, "longitude": 35.5300, "speed_knots": 11.2, "heading_deg": 75.0},
        {"mmsi": 538009876, "timestamp": (now - timedelta(minutes=120)).isoformat(), "latitude": 34.6500, "longitude": 33.0500, "speed_knots": 2.1, "heading_deg": 0.0},
    ]
    aligned_weather = [
        {
            "id": "levantine-buoy-1",
            "timestamp": now.isoformat(),
            "latitude": 34.4500,
            "longitude": 35.7800,
            "wind_speed": 11.0,
            "wind_direction": 290.0,
            "current_speed": 0.7,
            "current_direction": 115.0,
            "source": "SYNTHETIC_DEMO_BUOY",
            "metadata": {"demo": True},
        }
    ]

    pos_bytes = POSITIVE_IMAGE.read_bytes()
    mock_aligned = _build_mock_supabase(aligned_weather, vessels, aligned_positions)
    with patch("app.services.spill_detection_service.supabase", mock_aligned):
        pos_result = detect_spill(pos_bytes, "oc-0001.jpg", mode="historical")

    assert pos_result["spills_created"] >= 1
    assert len(pos_result["detections"]) == pos_result["spills_created"]
    assert all(d["polygon"] and len(d["polygon"]) >= 3 and d["area_km2"] > 0 for d in pos_result["detections"])
    assert all(dr["status"] == "normal" and dr["points"] == 5 for dr in pos_result["drift"])

    top_attr = pos_result["attribution"][0]
    assert top_attr["status"] == "calculated"
    assert len(top_attr["candidates"]) == 3
    assert [c["vessel_name"] for c in top_attr["candidates"]] == [
        "VESSEL ALPHA",
        "VESSEL BRAVO",
        "VESSEL CHARLIE",
    ]
    alpha = top_attr["candidates"][0]
    assert alpha["environment_score"] > 45.0
    assert 0.0 <= alpha["final_score"] <= 100.0

    # Same positive image with 53-day stale AIS -> 0 candidates, no_eligible_vessels
    stale_positions = [
        {
            "mmsi": p["mmsi"],
            "timestamp": "2026-10-10T13:43:11+00:00",
            "latitude": p["latitude"],
            "longitude": p["longitude"],
            "speed_knots": p["speed_knots"],
            "heading_deg": p["heading_deg"],
        }
        for p in aligned_positions
    ]
    mock_stale = _build_mock_supabase(aligned_weather, vessels, stale_positions)
    with patch("app.services.spill_detection_service.supabase", mock_stale):
        stale_result = detect_spill(pos_bytes, "oc-0001.jpg", mode="historical")

    assert stale_result["spills_created"] == pos_result["spills_created"]
    assert all(a["status"] == "no_eligible_vessels" and a["candidates"] == [] for a in stale_result["attribution"])

    # Negative image -> 0 detections, 0 spills, 0 drift, 0 attribution
    neg_bytes = NEGATIVE_IMAGE.read_bytes()
    mock_neg = _build_mock_supabase(aligned_weather, vessels, aligned_positions)
    with patch("app.services.spill_detection_service.supabase", mock_neg):
        neg_result = detect_spill(neg_bytes, "nc-0001-00-000001.jpg")

    assert neg_result["detections"] == []
    assert neg_result["spills_created"] == 0
    assert neg_result["drift"] == []
    assert neg_result["attribution"] == []
