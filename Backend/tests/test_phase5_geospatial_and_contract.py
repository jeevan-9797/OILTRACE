"""Phase 5 verification tests: DARTIS geospatial coordinate truth, reconciled demo alignment & frontend contracts."""

import csv
import hashlib
import os
import re
from pathlib import Path
from unittest.mock import patch

import pandas as pd

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")

from app.core.attribution_weights import ATTRIBUTION_WEIGHTS
from app.services.demo_scenario_service import DEMO_SCENARIO_CLOCK, get_demo_scenario
from app.services.georeferencing.dartis import (
    calculate_polygon_area_km2,
    get_image_metadata,
    pixel_to_geo,
    validate_metadata_catalog,
)
from app.services.spill_detection_service import detect_spill
from tests.test_phase3_database_integrity import InMemorySupabaseStore

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _load_dartis_tab_unique() -> pd.DataFrame:
    tab_path = REPO_ROOT / "datasets" / "dartis_original" / "DARTIS_2019.tab"
    lines = tab_path.read_text(encoding="utf-8", errors="replace").splitlines()
    start = next(i for i, l in enumerate(lines) if l.strip().endswith("*/")) + 1
    df = pd.read_csv(tab_path, sep="\t", skiprows=start)
    return df.drop_duplicates(subset=["IMAGE (jpg_file)"]).set_index("IMAGE (jpg_file)")


def test_geospatial_and_acquisition_catalogs_match_authoritative_dartis_tab():
    report = validate_metadata_catalog()
    assert report["valid"] is True
    assert report["total_rows"] == 596
    assert report["duplicate_filenames"] == []
    assert report["invalid_rows"] == []
    assert report["acquisition_mismatches"] == []

    # Superseded root CSV must not exist to prevent conflicting reads
    assert not (REPO_ROOT / "image_geospatial_metadata.csv").exists()
    archive_dir = REPO_ROOT / "evaluation" / "phase_5_frontend_and_geospatial" / "archive_superseded"
    if archive_dir.exists():
        assert (archive_dir / "backend_image_geospatial_metadata.transposed.csv").exists()

    geo_csv = REPO_ROOT / "Backend" / "data" / "image_geospatial_metadata.csv"
    acq_csv = REPO_ROOT / "Backend" / "data" / "image_acquisition_metadata.csv"
    with geo_csv.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert len(rows) == 596
    tab_path = REPO_ROOT / "datasets" / "dartis_original" / "DARTIS_2019.tab"
    if tab_path.exists():
        tab = _load_dartis_tab_unique()
        for r in rows:
            t = tab.loc[r["image"]]
            assert abs(float(r["ul_lon"]) - float(t["Longitude (patch_ul_lon)"])) < 1e-6
            assert abs(float(r["ul_lat"]) - float(t["Latitude (patch_ul_lat)"])) < 1e-6
            assert abs(float(r["br_lon"]) - float(t["Longitude (patch_br_lon)"])) < 1e-6
            assert abs(float(r["br_lat"]) - float(t["Latitude (patch_br_lat)"])) < 1e-6
    else:
        import json
        ref = json.loads((FIXTURES_DIR / "dartis_reference_catalog.json").read_text(encoding="utf-8"))
        assert hashlib.sha256(geo_csv.read_bytes()).hexdigest() == ref["geospatial_csv_sha256"]
        assert hashlib.sha256(acq_csv.read_bytes()).hexdigest() == ref["acquisition_csv_sha256"]
        by_img = {r["image"]: r for r in rows}
        for name, expected in ref["sample_corners"].items():
            r = by_img[name]
            assert abs(float(r["ul_lon"]) - expected["ul_lon"]) < 1e-6
            assert abs(float(r["ul_lat"]) - expected["ul_lat"]) < 1e-6
            assert abs(float(r["br_lon"]) - expected["br_lon"]) < 1e-6
            assert abs(float(r["br_lat"]) - expected["br_lat"]) < 1e-6


def test_sample_images_georeference_true_eastern_mediterranean_coordinates():
    expected_approx = {
        "oc-0001.jpg": (34.45, 35.79, "2019-01-01T03:42:35+00:00"),
        "oc-0009.jpg": (31.38, 34.28, "2019-01-11T15:48:36+00:00"),
        "ow-0040.jpg": (32.92, 33.91, "2019-02-12T03:42:57+00:00"),
        "nc-0023-00-000023.jpg": (35.41, 35.87, "2019-04-13T03:42:57+00:00"),
    }
    for img, (exp_lat, exp_lon, exp_acq) in expected_approx.items():
        meta = get_image_metadata(img)
        corners = {k: meta[k] for k in ("ul", "ur", "br", "bl")}
        c_lat, c_lon = pixel_to_geo(meta["width"] / 2.0, meta["height"] / 2.0, meta["width"], meta["height"], corners)
        assert abs(c_lat - exp_lat) < 0.15
        assert abs(c_lon - exp_lon) < 0.15
        assert meta["acquired_at"] == exp_acq
        assert meta["acquisition_time_verified"] is True


def test_demo_scenario_aligned_to_true_oc0001_footprint_and_preserves_weights():
    scen = get_demo_scenario("oc-0001.jpg", reference_time=DEMO_SCENARIO_CLOCK)
    assert scen is not None
    assert scen["scenario_id"] == "demo_oc_0001_levantine"
    env = scen["environment_records"][0]
    assert 34.0 <= env["latitude"] <= 35.0
    assert 35.0 <= env["longitude"] <= 36.2

    assert sum(ATTRIBUTION_WEIGHTS.values()) == 1.0
    pos_path = FIXTURES_DIR / "images" / "oc-0001.jpg"
    store = InMemorySupabaseStore()
    with patch("app.services.spill_detection_service.supabase", store):
        res = detect_spill(pos_path.read_bytes(), "oc-0001.jpg", mode="demo")

    assert res["investigation_mode"] == "demo"
    assert res["is_simulated"] is True
    top_lat, top_lon = res["detections"][0]["centroid"]
    assert 34.35 <= top_lat <= 34.55 and 35.70 <= top_lon <= 35.90
    cands = res["attribution"][0]["candidates"]
    assert [c["vessel_name"] for c in cands] == ["VESSEL ALPHA", "VESSEL BRAVO", "VESSEL CHARLIE"]
    assert cands[0]["environment_score"] is not None and cands[0]["environment_score"] > 0


def test_frontend_contract_integrity_no_hardcoded_hashes_or_north_sea_fakes():
    html = (REPO_ROOT / "index.html").read_text(encoding="utf-8")

    # Forbidden legacy hardcoded strings must never reappear
    for forbidden in (
        "7a8f9c01d2e3b4a5f6e7d8c9b0a1f2e3d4c5b6a7f8e9d0c1b2a3f4e5d6c7b8a9",
        "e9a7b2190c4217105a8f4920b75491c3d14872950be894c278912e9871fa01b2",
        "DARK_VESSEL",
        "COASTAL_ZONE",
        "BOOM_COORDS",
        "56.2394",
        "ADIOS2",
        "SAR-TARGET #DK-09",
        "MV Nordic Voyager",
        "-14.3 dB",
        "T +48h (Landfall)",
        "YOLOv8",
    ):
        assert forbidden not in html, f"Forbidden legacy token present in index.html: {forbidden}"

    # Required honest Phase 5 integrations
    for required in (
        'id="mode-selector"',
        'id="btn-load-demo"',
        'id="panel-provenance"',
        'id="val-environment"',
        'id="bar-environment"',
        'id="map-legend-count"',
        "crypto.subtle.digest",
        "No potential spill detected by the model.",
        "YOLO11n-seg",
    ):
        assert required in html, f"Required Phase 5 element missing from index.html: {required}"

    # Public demo oc-0001.jpg must exist and match authoritative fixture image byte-for-byte
    demo_pub = REPO_ROOT / "public" / "demo" / "oc-0001.jpg"
    demo_fixture = FIXTURES_DIR / "images" / "oc-0001.jpg"
    assert demo_pub.exists()
    assert demo_fixture.exists()
    assert hashlib.sha256(demo_pub.read_bytes()).hexdigest() == hashlib.sha256(demo_fixture.read_bytes()).hexdigest()
    demo_eval = REPO_ROOT / "evaluation" / "test_images" / "oc-0001.jpg"
    if demo_eval.exists():
        assert hashlib.sha256(demo_pub.read_bytes()).hexdigest() == hashlib.sha256(demo_eval.read_bytes()).hexdigest()
