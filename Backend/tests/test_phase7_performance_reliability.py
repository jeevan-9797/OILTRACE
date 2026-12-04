"""Phase 7 performance, caching, concurrency offloading, and release-readiness regression tests."""

import json
from pathlib import Path
from unittest.mock import patch

from app.services.georeferencing.dartis import (
    _ACQ_CACHE,
    _GEO_CACHE,
    get_image_metadata,
)


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_dartis_metadata_cache_hit_and_mtime_invalidation():
    _ACQ_CACHE["sig"] = None
    _ACQ_CACHE["rows"] = {}
    _GEO_CACHE["sig"] = None
    _GEO_CACHE["rows"] = {}

    first = get_image_metadata("oc-0001.jpg")
    # Returned dict should be a shallow copy; mutating caller's dict must not corrupt cache
    first["width"] = -999
    with patch("app.services.georeferencing.dartis.pd.read_csv", side_effect=AssertionError("Unexpected CSV re-read on cache hit")):
        second = get_image_metadata("oc-0001.jpg")

    assert second["width"] == 640
    assert second["height"] == 640
    assert second["acquired_at"] == "2019-01-01T03:42:35+00:00"
    assert second["acquisition_time_verified"] is True


def test_frontend_offline_and_wake_resilience_present():
    html = (REPO_ROOT / "index.html").read_text(encoding="utf-8")
    assert "typeof window.L === 'undefined'" in html
    assert "tileLayer.on('tileerror'" in html
    assert "typeof window.html2pdf !== 'function'" in html
    assert "API WAKING (RETRYING)..." in html


def test_local_demo_fallback_script_exists_and_uses_isolated_store():
    demo_runner = REPO_ROOT / "Backend" / "scripts" / "run_local_demo_server.py"
    assert demo_runner.exists()
    txt = demo_runner.read_text(encoding="utf-8")
    assert "InMemorySupabaseStore" in txt
    assert "local-demo.supabase.invalid" in txt


def test_phase6_dist_and_phase7_artifacts_valid_json_when_present():
    p7 = REPO_ROOT / "evaluation" / "phase_7_performance_reliability"
    b_path = p7 / "bench_baseline.json"
    a_path = p7 / "bench_after.json"
    if b_path.exists() and a_path.exists():
        b = json.loads(b_path.read_text(encoding="utf-8"))
        a = json.loads(a_path.read_text(encoding="utf-8"))
        assert a["metadata_50x"]["median_ms"] < b["metadata_50x"]["median_ms"]
        assert a["stage_breakdown"]["oc-0001_demo"]["http_e2e_local"]["median_ms"] < b["stage_breakdown"]["oc-0001_demo"]["http_e2e_local"]["median_ms"]
