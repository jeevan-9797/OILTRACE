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
    with patch("app.services.georeferencing.dartis.csv.DictReader", side_effect=AssertionError("Unexpected CSV re-read on cache hit")):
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


def test_pre_multipart_upload_admission_guards(monkeypatch):
    """Verify 503 slot guard and 413 envelope cap reject requests BEFORE multipart parsing or Pillow decode."""
    from fastapi.testclient import TestClient
    from app.core.security import _get_inference_semaphore, upload_rate_limiter
    from app.main import app

    upload_rate_limiter.reset()
    client = TestClient(app)

    monkeypatch.setenv("OILTRACE_MAX_UPLOAD_BYTES", "1024")
    with patch("app.api.routes.spills.validate_and_decode_image", side_effect=AssertionError("Should not decode oversized request")):
        oversized_resp = client.post(
            "/api/spills/detect",
            content=b"X" * (1024 + 70000),
            headers={"content-type": "multipart/form-data; boundary=----abc"},
        )
    assert oversized_resp.status_code == 413

    with patch("app.api.routes.spills.validate_and_decode_image", side_effect=AssertionError("Should not decode streamed oversized request")):
        stream_gen = (b"X" * 16384 for _ in range(10))
        streamed_resp = client.post(
            "/api/spills/detect",
            content=stream_gen,
            headers={"content-type": "multipart/form-data; boundary=----abc"},
        )
    assert streamed_resp.status_code == 413

    monkeypatch.setenv("OILTRACE_MAX_CONCURRENT_INFERENCE", "1")
    monkeypatch.setenv("OILTRACE_INFERENCE_QUEUE_TIMEOUT_SEC", "0.05")
    sem, _ = _get_inference_semaphore()
    assert sem.acquire(blocking=False) is True
    try:
        with patch("app.api.routes.spills.read_upload_with_limit", side_effect=AssertionError("Should not read upload while busy")):
            busy_resp = client.post(
                "/api/spills/detect",
                files={"image": ("oc-0001.jpg", b"\xff\xd8\xff\xe0test", "image/jpeg")},
            )
    finally:
        sem.release()
    assert busy_resp.status_code == 503
    assert busy_resp.headers.get("retry-after") == "5"


def test_cancelled_background_inference_retains_slot_until_worker_exits(monkeypatch):
    """Cancellation of awaiting request must NOT release the inference slot while worker still runs."""
    import asyncio
    import threading
    from starlette.requests import Request
    from app.api.routes import spills as spills_route
    from app.core.security import acquire_inference_slot_async, _get_inference_semaphore

    monkeypatch.setenv("OILTRACE_MAX_CONCURRENT_INFERENCE", "1")
    monkeypatch.setenv("OILTRACE_INFERENCE_QUEUE_TIMEOUT_SEC", "0.05")
    sem, _ = _get_inference_semaphore()

    worker_entered = threading.Event()
    allow_worker_exit = threading.Event()
    worker_finished = threading.Event()
    bg_threads: list[threading.Thread] = []

    def slow_detect(*args, **kwargs):
        worker_entered.set()
        allow_worker_exit.wait(timeout=3.0)
        worker_finished.set()
        return {"detections": [], "spills_created": 0}

    async def detached_threadpool(fn, *args, **kwargs):
        # Simulate ASGI timeout/disconnect raising CancelledError while worker thread continues running
        t = threading.Thread(target=fn, args=args, kwargs=kwargs, daemon=True)
        bg_threads.append(t)
        t.start()
        worker_entered.wait(timeout=2.0)
        raise asyncio.CancelledError("simulated client disconnect during inference")

    class _DummyUpload:
        filename = "oc-0001.jpg"
        content_type = "image/jpeg"
        async def close(self):
            return None

    async def drive():
        req = Request({
            "type": "http",
            "method": "POST",
            "path": "/api/spills/detect",
            "headers": [],
            "client": ("127.0.0.1", 12345),
        })
        try:
            async with acquire_inference_slot_async() as lease:
                req.state.upload_guard_applied = True
                req.state.inference_slot_lease = lease
                with (
                    patch("app.api.routes.spills.read_upload_with_limit", return_value=b"\xff\xd8\xff\xe0" + b"\x00" * 64),
                    patch("app.api.routes.spills.validate_and_decode_image", return_value=(64, 64, "JPEG")),
                    patch("app.api.routes.spills.detect_spill", side_effect=slow_detect),
                    patch("app.api.routes.spills.run_in_threadpool", side_effect=detached_threadpool),
                ):
                    try:
                        await spills_route.detect_oil_spill(req, image=_DummyUpload())
                    except asyncio.CancelledError:
                        pass

            # Middleware scope has exited, yet worker thread is STILL inside slow_detect: slot MUST stay held
            busy_check = sem.acquire(blocking=False)
            if busy_check:
                sem.release()
            assert busy_check is False

            allow_worker_exit.set()
            for t in bg_threads:
                t.join(timeout=3.0)
            assert worker_finished.is_set() is True

            reacquired = sem.acquire(blocking=False)
            assert reacquired is True
            sem.release()
        finally:
            allow_worker_exit.set()
            for t in bg_threads:
                t.join(timeout=1.0)

    asyncio.run(drive())
