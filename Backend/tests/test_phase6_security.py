"""Phase 6 security regression suite: upload validation, rate limiting, CORS, error hygiene, SQL & frontend checks."""

from io import BytesIO
import json
from pathlib import Path
import re
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.core.security import upload_rate_limiter, _get_inference_semaphore
from app.main import app


REPO_ROOT = Path(__file__).resolve().parents[2]
client = TestClient(app)


def _make_png_bytes(width: int = 32, height: int = 32) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color=(20, 40, 60)).save(buf, format="PNG")
    return buf.getvalue()


def _make_jpg_bytes(width: int = 32, height: int = 32) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color=(15, 30, 45)).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _reset_rate_limiter(monkeypatch):
    upload_rate_limiter.reset()
    monkeypatch.delenv("OILTRACE_UPLOAD_API_KEY", raising=False)
    monkeypatch.delenv("OILTRACE_REQUIRE_UPLOAD_API_KEY", raising=False)
    monkeypatch.delenv("OILTRACE_TRUST_PROXY", raising=False)
    yield
    upload_rate_limiter.reset()


def test_01_oversized_upload_rejected_413_before_pipeline(monkeypatch):
    monkeypatch.setenv("OILTRACE_MAX_UPLOAD_BYTES", "2048")
    payload = _make_jpg_bytes(256, 256)
    # Pad valid bytes cleanly past 2048 bytes to trigger stream cap even without relying on Content-Length
    oversized = payload + (b"\x00" * 3000)
    with patch("app.api.routes.spills.detect_spill") as mock_detect:
        resp = client.post(
            "/api/spills/detect",
            files={"image": ("oc-0001.jpg", oversized, "image/jpeg")},
        )
    assert resp.status_code == 413
    assert "exceeds maximum" in resp.json()["detail"].lower()
    mock_detect.assert_not_called()


def test_02_empty_upload_rejected_400():
    resp = client.post(
        "/api/spills/detect",
        files={"image": ("oc-0001.jpg", b"", "image/jpeg")},
    )
    assert resp.status_code == 400
    assert "empty" in resp.json()["detail"].lower()


@pytest.mark.parametrize(
    "bad_name",
    [
        "payload.html",
        "payload.svg",
        "payload.exe",
        "oc-0001.jpg.exe",
        "script.js",
    ],
)
def test_03_disallowed_extensions_rejected_400(bad_name):
    resp = client.post(
        "/api/spills/detect",
        files={"image": (bad_name, _make_jpg_bytes(), "application/octet-stream")},
    )
    assert resp.status_code == 400
    assert "invalid file type" in resp.json()["detail"].lower()


@pytest.mark.parametrize(
    "traversal_name",
    [
        "../../etc/passwd.jpg",
        "..\\..\\Windows\\win.ini.jpg",
        "subdir/oc-0001.jpg",
        "C:\\temp\\oc-0001.jpg",
        "bad\x00name.jpg",
        "a" * 200 + ".jpg",
    ],
)
def test_04_path_traversal_and_unsafe_filenames_rejected_400(traversal_name):
    from app.core.security import ValidationSecurityError, sanitize_upload_filename

    with pytest.raises(ValidationSecurityError) as exc_info:
        sanitize_upload_filename(traversal_name)
    assert exc_info.value.status_code == 400

    # Also verify HTTP layer rejects raw path-like filenames that clients do not basename-strip
    if not traversal_name.startswith("C:\\"):
        resp = client.post(
            "/api/spills/detect",
            files={"image": (traversal_name, _make_jpg_bytes(), "image/jpeg")},
        )
        assert resp.status_code == 400


@pytest.mark.parametrize(
    "disguised_bytes",
    [
        b"<html><script>alert(1)</script></html>",
        b"%PDF-1.4\n1 0 obj\n<<>>\nendobj",
        b"MZ\x90\x00\x03\x00\x00\x00",
        _make_png_bytes(),  # PNG bytes falsely uploaded with .jpg extension
    ],
)
def test_05_magic_byte_and_mime_spoofing_rejected_415(disguised_bytes):
    with patch("app.api.routes.spills.detect_spill") as mock_detect:
        resp = client.post(
            "/api/spills/detect",
            files={"image": ("oc-0001.jpg", disguised_bytes, "image/jpeg")},
        )
    assert resp.status_code == 415
    assert "signature" in resp.json()["detail"].lower() or "match" in resp.json()["detail"].lower()
    mock_detect.assert_not_called()


def test_06_corrupted_jpeg_returns_400_not_500():
    corrupt_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01" + b"\xab" * 64
    with patch("app.api.routes.spills.detect_spill") as mock_detect:
        resp = client.post(
            "/api/spills/detect",
            files={"image": ("oc-0001.jpg", corrupt_jpg, "image/jpeg")},
        )
    assert resp.status_code == 400
    assert "corrupted" in resp.json()["detail"].lower()
    mock_detect.assert_not_called()


def test_07_image_dimension_and_pixel_limit_decompression_guard_413(monkeypatch):
    monkeypatch.setenv("OILTRACE_MAX_IMAGE_DIM", "64")
    monkeypatch.setenv("OILTRACE_MAX_IMAGE_PIXELS", "4096")
    large_dim_png = _make_png_bytes(128, 128)
    resp = client.post(
        "/api/spills/detect",
        files={"image": ("scene.png", large_dim_png, "image/png")},
    )
    assert resp.status_code == 413
    assert "limit" in resp.json()["detail"].lower()


def test_08_optional_upload_api_key_enforcement(monkeypatch):
    monkeypatch.setenv("OILTRACE_UPLOAD_API_KEY", "test-secret-key-123")
    jpg_bytes = _make_jpg_bytes()

    r_missing = client.post("/api/spills/detect", files={"image": ("oc-0001.jpg", jpg_bytes, "image/jpeg")})
    assert r_missing.status_code == 401

    r_wrong = client.post(
        "/api/spills/detect",
        files={"image": ("oc-0001.jpg", jpg_bytes, "image/jpeg")},
        headers={"X-API-Key": "wrong-key"},
    )
    assert r_wrong.status_code == 403

    with patch("app.api.routes.spills.detect_spill", return_value={"detections": [], "spills_created": 0}):
        r_ok = client.post(
            "/api/spills/detect",
            files={"image": ("oc-0001.jpg", jpg_bytes, "image/jpeg")},
            headers={"X-API-Key": "test-secret-key-123"},
        )
    assert r_ok.status_code == 200


def test_09_rate_limiter_enforces_429_and_blocks_spoofed_xff(monkeypatch):
    monkeypatch.setenv("OILTRACE_RATE_LIMIT_REQUESTS", "2")
    monkeypatch.setenv("OILTRACE_RATE_LIMIT_WINDOW_SEC", "60")
    monkeypatch.setenv("OILTRACE_TRUST_PROXY", "false")
    jpg_bytes = _make_jpg_bytes()

    with patch("app.api.routes.spills.detect_spill", return_value={"detections": [], "spills_created": 0}):
        r1 = client.post(
            "/api/spills/detect",
            files={"image": ("oc-0001.jpg", jpg_bytes, "image/jpeg")},
            headers={"X-Forwarded-For": "1.1.1.1"},
        )
        r2 = client.post(
            "/api/spills/detect",
            files={"image": ("oc-0001.jpg", jpg_bytes, "image/jpeg")},
            headers={"X-Forwarded-For": "2.2.2.2"},
        )
        # Spoofed X-Forwarded-For must NOT bypass rate limit when OILTRACE_TRUST_PROXY=false
        r3 = client.post(
            "/api/spills/detect",
            files={"image": ("oc-0001.jpg", jpg_bytes, "image/jpeg")},
            headers={"X-Forwarded-For": "3.3.3.3"},
        )

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429
    assert int(r3.headers.get("retry-after", "0")) >= 1


def test_09b_trusted_proxy_rightmost_hop_prevents_xff_spoofing(monkeypatch):
    from starlette.requests import Request
    from app.core.security import get_client_ip

    monkeypatch.setenv("OILTRACE_TRUST_PROXY", "true")
    monkeypatch.setenv("OILTRACE_TRUSTED_PROXY_HOPS", "1")
    scope = {
        "type": "http",
        "headers": [(b"x-forwarded-for", b"1.2.3.4, 198.51.100.77")],
        "client": ("10.0.0.5", 12345),
    }
    assert get_client_ip(Request(scope)) == "198.51.100.77"


def test_10_inference_concurrency_guard_returns_503_when_saturated(monkeypatch):
    monkeypatch.setenv("OILTRACE_MAX_CONCURRENT_INFERENCE", "1")
    monkeypatch.setenv("OILTRACE_INFERENCE_QUEUE_TIMEOUT_SEC", "0.1")
    sem, _ = _get_inference_semaphore()
    jpg_bytes = _make_jpg_bytes()

    acquired = sem.acquire(blocking=False)
    assert acquired is True
    try:
        resp = client.post(
            "/api/spills/detect",
            files={"image": ("oc-0001.jpg", jpg_bytes, "image/jpeg")},
        )
    finally:
        sem.release()

    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "5"


@pytest.mark.parametrize(
    "untrusted_origin",
    [
        "https://attacker-app.vercel.app",
        "https://evil-proxy.onrender.com",
        "https://evil.example.com",
    ],
)
def test_11_cors_blocks_untrusted_origins_and_disables_credentials(untrusted_origin):
    resp = client.options(
        "/api/health",
        headers={
            "Origin": untrusted_origin,
            "Access-Control-Request-Method": "POST",
        },
    )
    assert "access-control-allow-origin" not in resp.headers
    assert resp.headers.get("access-control-allow-credentials") != "true"


@pytest.mark.parametrize(
    "trusted_origin",
    [
        "https://oil-trace-two.vercel.app",
        "http://localhost:5173",
        "http://127.0.0.1:3000",
    ],
)
def test_12_cors_allows_only_explicit_origins(trusted_origin):
    resp = client.options(
        "/api/health",
        headers={
            "Origin": trusted_origin,
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.headers.get("access-control-allow-origin") == trusted_origin
    assert resp.headers.get("access-control-allow-credentials") is None


def test_13_safe_error_responses_and_security_headers():
    # Health check must never leak raw DB connection/credentials in HTTP 503 JSON
    from tests.conftest import missing_batch_rpc

    mock_sb = MagicMock()
    mock_sb.rpc.side_effect = missing_batch_rpc()
    mock_sb.table.side_effect = RuntimeError("psycopg2://postgres:SUPER_SECRET_PW@db.internal:5432/postgres failed")
    with patch("app.api.routes.health.supabase", mock_sb):
        r_health = client.get("/api/health")
    assert r_health.status_code == 503
    body = r_health.json()
    assert "SUPER_SECRET_PW" not in json.dumps(body)
    assert "error" not in body
    assert r_health.headers.get("x-content-type-options") == "nosniff"
    assert r_health.headers.get("x-frame-options") == "DENY"
    assert "no-store" in r_health.headers.get("cache-control", "")

    # Detect internal failure must return safe ref without exception string leak
    jpg_bytes = _make_jpg_bytes()
    with patch("app.api.routes.spills.detect_spill", side_effect=RuntimeError("LEAK_INTERNAL_TRACEBACK_XYZ")):
        r_detect = client.post("/api/spills/detect", files={"image": ("oc-0001.jpg", jpg_bytes, "image/jpeg")})
    assert r_detect.status_code == 500
    assert "LEAK_INTERNAL_TRACEBACK_XYZ" not in r_detect.json()["detail"]
    assert "ref:" in r_detect.json()["detail"]


def test_14_path_param_validation_and_readonly_get_endpoints():
    # Invalid spill_id & mmsi rejected cleanly
    assert client.get("/api/spills/SP 001;DROP").status_code == 400
    assert client.get("/api/spills/SP$BAD/attribution").status_code == 400
    assert client.get("/api/spills/SP$BAD/drift").status_code == 400
    assert client.get("/api/spills/SP$BAD/vessels").status_code == 400
    assert client.get("/api/vessels/not-digits-mmsi").status_code == 400
    assert client.get("/api/vessels/1234567890123456").status_code == 400

    # Legacy GET endpoints must NEVER mutate DB via save_to_db=True
    def _table_side_effect(table_name):
        m = MagicMock()
        m.select.return_value = m
        m.eq.return_value = m
        m.limit.return_value = m
        m.order.return_value = m
        if table_name == "spills":
            m.execute.return_value = MagicMock(
                data=[{
                    "id": "uuid-legacy",
                    "spill_code": "SP-001",
                    "detected": True,
                    "centroid_latitude": 18.92,
                    "centroid_longitude": 72.75,
                    "area_km2": 10.0,
                    "confidence": 0.9,
                    "polygon": {},
                    "detected_at": "2026-08-24T06:30:00+00:00",
                    "estimated_origin_at": "2026-08-24T01:15:00+00:00",
                    "estimated_age_hours": 5.25,
                    "status": "investigating",
                    "source_image_id": None,
                }]
            )
        else:
            m.execute.return_value = MagicMock(data=[])
        return m

    mock_sb = MagicMock()
    mock_sb.table.side_effect = _table_side_effect

    with (
        patch("app.api.routes.attribution.supabase", mock_sb),
        patch("app.api.routes.attribution.calculate_attribution_for_spill", return_value=[]) as mock_attr_fn,
    ):
        resp_a = client.get("/api/spills/SP-001/attribution")
    assert resp_a.status_code == 200
    assert mock_attr_fn.call_args.kwargs.get("save_to_db") is False

    with (
        patch("app.api.routes.spill_details.supabase", mock_sb),
        patch("app.api.routes.spill_details.calculate_attribution_for_spill", return_value=[]) as mock_det_attr_fn,
    ):
        resp_d = client.get("/api/spills/SP-001")
    assert resp_d.status_code == 200
    assert mock_det_attr_fn.call_args.kwargs.get("save_to_db") is False


def test_15_sql_security_migrations_and_rpc_hardening():
    sql05 = (REPO_ROOT / "05_phase3_integrity_constraints_and_indexes.sql").read_text(encoding="utf-8")
    assert "SET search_path = public, pg_temp" in sql05
    assert "REVOKE ALL ON FUNCTION persist_spill_detection_batch(JSONB, JSONB) FROM PUBLIC" in sql05
    assert "GRANT EXECUTE ON FUNCTION persist_spill_detection_batch(JSONB, JSONB) TO service_role" in sql05

    sql08 = (REPO_ROOT / "08_phase6_rls_and_rpc_security_review_only.sql").read_text(encoding="utf-8")
    assert "ENABLE ROW LEVEL SECURITY" in sql08
    assert 'DROP POLICY IF EXISTS "Public Read spills"' in sql08
    assert "REVOKE ALL ON FUNCTION public.persist_spill_detection_batch" in sql08
    assert "ai_detections_orphan_archive" in sql08


def test_16_frontend_sri_csp_evidence_export_and_demo_asset_tracked():
    html = (REPO_ROOT / "index.html").read_text(encoding="utf-8")
    assert 'integrity="sha384-Yv5O+t3uE3hunW8uyrbpPW3iw6/5/Y7HitWJBLgqfMoA36NogMmy+8wWZMpn3HWc"' in html
    assert 'integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo="' in html
    assert 'name="referrer" content="strict-origin-when-cross-origin"' in html
    assert "buildEvidenceDigestPayload" in html
    assert "btn-modal-export-json" in html
    assert not re.search(r"\beval\s*\(|new Function\s*\(", html)

    vercel_cfg = json.loads((REPO_ROOT / "vercel.json").read_text(encoding="utf-8"))
    header_keys = {h["key"] for block in vercel_cfg.get("headers", []) for h in block.get("headers", [])}
    assert {"X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy", "Content-Security-Policy"}.issubset(header_keys)

    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "!public/demo/oc-0001.jpg" in gitignore
    assert (REPO_ROOT / "public" / "demo" / "oc-0001.jpg").exists()
