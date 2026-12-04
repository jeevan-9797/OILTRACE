"""Phase 4 verification tests: dataset metadata, annotation integrity, checkpoint identity & edge cases."""

import csv
import hashlib
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.core.attribution_weights import ATTRIBUTION_WEIGHTS
from app.services.ai.inference import MODEL_PATH, run_inference
from app.services.georeferencing.dartis import (
    calculate_polygon_area_km2,
    get_image_metadata,
    validate_metadata_catalog,
)
from app.services.spill_detection_service import detect_spill

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
EXPECTED_TRAIN2_SHA256 = "5513012ccdd438816b80a091a17ee05610c9597704d6a0a7db4b0670711997c6"


def test_dataset_metadata_and_recovered_acquisition_timestamps():
    report = validate_metadata_catalog()
    assert report["valid"] is True
    assert report["total_rows"] == 596
    assert report["duplicate_filenames"] == []
    assert report["invalid_rows"] == []
    assert report["acquisition_mismatches"] == []

    acq_csv = REPO_ROOT / "Backend" / "data" / "image_acquisition_metadata.csv"
    rows = list(csv.DictReader(acq_csv.open(newline="", encoding="utf-8")))
    assert len(rows) == 596
    assert all(r["acquisition_time_verified"].lower() == "true" and r["acquired_at"] for r in rows)

    oc1 = get_image_metadata("oc-0001.jpg")
    nc23 = get_image_metadata("nc-0023-00-000023.jpg")
    # Distinct Sentinel-1 acquisitions (never copied from one global 2019-04-13 constant)
    assert oc1["acquired_at"] == "2019-01-01T03:42:35+00:00"
    assert nc23["acquired_at"] == "2019-04-13T03:42:57+00:00"
    assert oc1["acquired_at"] != nc23["acquired_at"]


def test_recovered_dartis_annotations_and_clean_split_disjointness():
    manifest_csv = FIXTURES_DIR / "08_DATASET_SPLIT_MANIFEST.csv"
    eval_manifest = REPO_ROOT / "evaluation" / "phase_4_ai_improvement" / "08_DATASET_SPLIT_MANIFEST.csv"
    assert manifest_csv.exists()
    if eval_manifest.exists():
        assert hashlib.sha256(manifest_csv.read_bytes()).hexdigest() == hashlib.sha256(eval_manifest.read_bytes()).hexdigest()

    rows = list(csv.DictReader(manifest_csv.open(newline="", encoding="utf-8")))
    by_split = {}
    scenes_by_split = {}
    for r in rows:
        sp = r["split"]
        by_split.setdefault(sp, []).append(r)
        for sid in r["sentinel_id"].split(";"):
            if sid.strip():
                scenes_by_split.setdefault(sp, set()).add(sid.strip())

    # Zero scene overlap between train, val, test
    assert not (scenes_by_split["train"] & scenes_by_split["val"])
    assert not (scenes_by_split["train"] & scenes_by_split["test"])
    assert not (scenes_by_split["val"] & scenes_by_split["test"])

    # XML annotation integrity for positive oc-0001.xml
    xml_path = REPO_ROOT / "datasets" / "dartis_original" / "annotations" / "oc" / "oc-0001.xml"
    if xml_path.exists():
        root = ET.parse(xml_path).getroot()
        assert root.find("segmented").text == "0"
        objs = root.findall("object")
        assert len(objs) == 5
        for o in objs:
            assert o.find("polygon") is None
            b = o.find("bndbox")
            xmin, ymin, xmax, ymax = [float(b.find(t).text) for t in ("xmin", "ymin", "xmax", "ymax")]
            assert 0 <= xmin < xmax <= 640
            assert 0 <= ymin < ymax <= 640


def test_checkpoint_identity_sha256_and_identical_train2_copies():
    be_weights = REPO_ROOT / "Backend" / "runs" / "segment" / "train-2" / "weights" / "best.pt"
    rt_weights = REPO_ROOT / "runs" / "segment" / "train-2" / "weights" / "best.pt"
    assert be_weights.exists()
    be_sha = hashlib.sha256(be_weights.read_bytes()).hexdigest()
    assert be_sha == EXPECTED_TRAIN2_SHA256
    assert MODEL_PATH.resolve() == be_weights.resolve()
    if rt_weights.exists():
        assert hashlib.sha256(rt_weights.read_bytes()).hexdigest() == EXPECTED_TRAIN2_SHA256


def test_model_output_compatibility_zero_and_multiple_detections():
    neg_path = FIXTURES_DIR / "images" / "nc-0001-00-000001.jpg"
    pos_path = FIXTURES_DIR / "images" / "oc-0001.jpg"

    out_zero = run_inference(str(neg_path), confidence=0.20)
    assert out_zero["image_width"] == 640
    assert out_zero["image_height"] == 640
    assert out_zero["detections"] == []

    out_multi = run_inference(str(pos_path), confidence=0.20)
    assert len(out_multi["detections"]) >= 2
    for det in out_multi["detections"]:
        assert 0.20 <= det["confidence"] <= 1.0
        assert len(det["bbox"]) == 4
        assert len(det["centroid"]) == 2
        assert det["polygon"] is not None and len(det["polygon"]) >= 3
        assert det["area_pixels"] > 0


def test_missing_metadata_and_invalid_polygons_edge_cases():
    from tests.conftest import missing_batch_rpc

    mock_sb = MagicMock()
    mock_sb.rpc.side_effect = missing_batch_rpc()
    neg_bytes = (FIXTURES_DIR / "images" / "nc-0001-00-000001.jpg").read_bytes()
    with patch("app.services.spill_detection_service.supabase", mock_sb):
        with pytest.raises(ValueError, match="No DARTIS metadata found"):
            detect_spill(neg_bytes, "nonexistent_scene_999.jpg", mode="historical")

    # Degenerate or empty polygons must return None safely instead of crashing
    assert calculate_polygon_area_km2(None) is None
    assert calculate_polygon_area_km2([]) is None
    assert calculate_polygon_area_km2([[35.8, 34.4], [35.81, 34.41]]) is None

    # Weights and thresholds unchanged
    assert ATTRIBUTION_WEIGHTS == {
        "spatial": 0.25,
        "trajectory": 0.25,
        "temporal": 0.20,
        "environment": 0.20,
        "behaviour": 0.10,
    }
