"""Application security, upload validation, rate limiting, concurrency, and CORS helpers."""

import asyncio
from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager
import hmac
from io import BytesIO
import logging
import os
import re
import threading
import time
import uuid

from fastapi import HTTPException, Request
from PIL import Image, UnidentifiedImageError

logger = logging.getLogger("oiltrace.security")

# Extension -> expected PIL format & magic-byte signatures
ALLOWED_IMAGE_FORMATS: dict[str, tuple[str, tuple[bytes, ...]]] = {
    ".jpg": ("JPEG", (b"\xff\xd8\xff",)),
    ".jpeg": ("JPEG", (b"\xff\xd8\xff",)),
    ".png": ("PNG", (b"\x89PNG\r\n\x1a\n",)),
    ".tif": ("TIFF", (b"II*\x00", b"MM\x00*")),
    ".tiff": ("TIFF", (b"II*\x00", b"MM\x00*")),
    ".bmp": ("BMP", (b"BM",)),
}

DEFAULT_MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB (DARTIS scenes ~50-150 KB; fits 512 MB RAM budget)
DEFAULT_MULTIPART_OVERHEAD_BYTES = 64 * 1024  # Multipart headers/boundary allowance before form parsing
DEFAULT_MAX_IMAGE_PIXELS = 25_000_000        # ~5000 x 5000 decompression-bomb guard
DEFAULT_MAX_IMAGE_DIM = 8192                 # Max width or height in pixels
CHUNK_SIZE_BYTES = 64 * 1024

SPILL_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MMSI_RE = re.compile(r"^[0-9]{1,15}$")
SAFE_FILENAME_CHAR_RE = re.compile(r"^[A-Za-z0-9._ -]{1,180}$")

DEFAULT_ALLOWED_ORIGINS = (
    "https://oil-trace-two.vercel.app,"
    "http://localhost:3000,"
    "http://127.0.0.1:3000,"
    "http://localhost:5173,"
    "http://127.0.0.1:5173"
)
DEFAULT_ALLOWED_ORIGIN_REGEX = r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"


class ValidationSecurityError(Exception):
    """Structured client-safe validation/security error mapped to an HTTP status code."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def new_error_ref() -> str:
    """Short opaque error reference id for server-side log correlation."""
    return uuid.uuid4().hex[:8]


def get_max_upload_bytes() -> int:
    raw = os.getenv("OILTRACE_MAX_UPLOAD_BYTES", str(DEFAULT_MAX_UPLOAD_BYTES)).strip()
    try:
        val = int(raw)
        return max(1024, val)
    except ValueError:
        return DEFAULT_MAX_UPLOAD_BYTES


def get_upload_envelope_limit_bytes() -> int:
    """Maximum raw HTTP request body size allowed before multipart form parsing."""
    return get_max_upload_bytes() + DEFAULT_MULTIPART_OVERHEAD_BYTES


def get_max_image_pixels() -> int:
    raw = os.getenv("OILTRACE_MAX_IMAGE_PIXELS", str(DEFAULT_MAX_IMAGE_PIXELS)).strip()
    try:
        val = int(raw)
        return max(1024, val)
    except ValueError:
        return DEFAULT_MAX_IMAGE_PIXELS


def get_max_image_dim() -> int:
    raw = os.getenv("OILTRACE_MAX_IMAGE_DIM", str(DEFAULT_MAX_IMAGE_DIM)).strip()
    try:
        val = int(raw)
        return max(64, val)
    except ValueError:
        return DEFAULT_MAX_IMAGE_DIM


def sanitize_upload_filename(filename: str | None) -> tuple[str, str]:
    """
    Validate and sanitize an uploaded filename against traversal and disallowed extensions.

    Returns (clean_filename, normalized_extension).
    """
    if not filename or not str(filename).strip():
        raise ValidationSecurityError(400, "No filename provided.")

    raw_name = str(filename)
    if "\x00" in raw_name:
        raise ValidationSecurityError(400, "Invalid filename: null bytes are not allowed.")

    if "/" in raw_name or "\\" in raw_name or ".." in raw_name or ":" in raw_name:
        raise ValidationSecurityError(
            400,
            "Invalid filename: path traversal or directory characters are not allowed.",
        )

    clean_name = raw_name.strip()
    if len(clean_name) > 180 or not SAFE_FILENAME_CHAR_RE.match(clean_name):
        raise ValidationSecurityError(
            400,
            "Invalid filename: unsupported characters or excessive length.",
        )

    _, ext = os.path.splitext(clean_name)
    normalized_ext = ext.lower()
    if normalized_ext not in ALLOWED_IMAGE_FORMATS:
        allowed_str = ", ".join(sorted(ALLOWED_IMAGE_FORMATS.keys()))
        raise ValidationSecurityError(
            400,
            f"Invalid file type '{normalized_ext}'. Allowed: {allowed_str}",
        )

    return clean_name, normalized_ext


async def read_upload_with_limit(
    upload_file,
    content_length_header: str | None = None,
    max_bytes: int | None = None,
) -> bytes:
    """Stream-read an uploaded file with hard memory and size bounds (HTTP 413 on overflow)."""
    limit = max_bytes if max_bytes is not None else get_max_upload_bytes()

    if content_length_header:
        try:
            declared = int(content_length_header)
            if declared > limit:
                raise ValidationSecurityError(
                    413,
                    f"File exceeds maximum allowed upload size of {limit} bytes.",
                )
        except ValueError:
            pass

    chunks: list[bytes] = []
    total = 0

    while True:
        chunk = await upload_file.read(CHUNK_SIZE_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            chunks.clear()
            raise ValidationSecurityError(
                413,
                f"File exceeds maximum allowed upload size of {limit} bytes.",
            )
        chunks.append(chunk)

    data = b"".join(chunks)
    if len(data) == 0:
        raise ValidationSecurityError(400, "Uploaded file is empty.")

    return data


def validate_and_decode_image(image_bytes: bytes, safe_ext: str) -> tuple[int, int, str]:
    """
    Verify magic bytes, PIL header format, pixel limits, and full frame decode.

    Prevents disguised non-image uploads, decompression bombs, and corrupted JPEGs
    from causing unhandled HTTP 500 failures inside YOLO/OpenCV.
    """
    ext = safe_ext.lower()
    if ext not in ALLOWED_IMAGE_FORMATS:
        raise ValidationSecurityError(400, "Invalid file type.")

    expected_format, magic_prefixes = ALLOWED_IMAGE_FORMATS[ext]
    if not any(image_bytes.startswith(prefix) for prefix in magic_prefixes):
        raise ValidationSecurityError(
            415,
            "Invalid file signature or mismatched image format.",
        )

    max_pixels = get_max_image_pixels()
    max_dim = get_max_image_dim()
    prev_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with Image.open(BytesIO(image_bytes)) as img:
            detected_format = (img.format or "").upper()
            if detected_format != expected_format:
                raise ValidationSecurityError(
                    415,
                    "Uploaded image contents do not match the declared file extension.",
                )
            width, height = img.size
            if width <= 0 or height <= 0:
                raise ValidationSecurityError(400, "Invalid image dimensions.")
            if width > max_dim or height > max_dim or (width * height) > max_pixels:
                raise ValidationSecurityError(
                    413,
                    f"Image dimensions ({width}x{height}) exceed safety limits.",
                )
            img.verify()

        # Re-open and force full pixel decode to catch truncated/corrupt streams early
        with Image.open(BytesIO(image_bytes)) as img_full:
            img_full.load()
            width, height = img_full.size
            fmt = (img_full.format or expected_format).upper()

        return int(width), int(height), fmt
    except ValidationSecurityError:
        raise
    except Image.DecompressionBombError:
        raise ValidationSecurityError(413, "Image pixel count exceeds decompression-bomb safety limit.")
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError):
        raise ValidationSecurityError(400, "Corrupted or unreadable image file.")
    finally:
        Image.MAX_IMAGE_PIXELS = prev_limit


def get_client_ip(request: Request) -> str:
    """Resolve client IP safely without trusting spoofable X-Forwarded-For unless enabled."""
    trust_proxy = os.getenv("OILTRACE_TRUST_PROXY", "false").strip().lower() == "true"
    if trust_proxy:
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            hops = [h.strip() for h in xff.split(",") if h.strip()]
            if hops:
                try:
                    proxy_hops = max(1, int(os.getenv("OILTRACE_TRUSTED_PROXY_HOPS", "1").strip()))
                except ValueError:
                    proxy_hops = 1
                idx = max(0, len(hops) - proxy_hops)
                candidate = hops[idx]
                if candidate and len(candidate) <= 64:
                    return candidate
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def verify_optional_upload_api_key(request: Request) -> None:
    """
    Enforce X-API-Key / Bearer token when OILTRACE_UPLOAD_API_KEY is configured.

    When unset (default prototype demo configuration), public demo access stays enabled
    and protected by upload validation, rate limiting, and inference concurrency limits.
    """
    configured_key = os.getenv("OILTRACE_UPLOAD_API_KEY", "").strip()
    require_flag = os.getenv("OILTRACE_REQUIRE_UPLOAD_API_KEY", "false").strip().lower() == "true"

    if not configured_key and not require_flag:
        return

    if not configured_key and require_flag:
        raise HTTPException(
            status_code=503,
            detail="Upload authentication is required but not configured on the server.",
        )

    provided = request.headers.get("x-api-key", "").strip()
    if not provided:
        auth_header = request.headers.get("authorization", "").strip()
        if auth_header.lower().startswith("bearer "):
            provided = auth_header[7:].strip()

    if not provided:
        raise HTTPException(status_code=401, detail="Missing upload API key.")

    if not hmac.compare_digest(provided, configured_key):
        raise HTTPException(status_code=403, detail="Invalid upload API key.")


class SlidingWindowRateLimiter:
    """Thread-safe in-memory per-IP sliding-window rate limiter (single-worker scope)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()

    def check(self, client_key: str) -> tuple[bool, int]:
        max_req_raw = os.getenv("OILTRACE_RATE_LIMIT_REQUESTS", "15").strip()
        window_raw = os.getenv("OILTRACE_RATE_LIMIT_WINDOW_SEC", "60").strip()
        try:
            max_requests = int(max_req_raw)
        except ValueError:
            max_requests = 15
        try:
            window_sec = float(window_raw)
        except ValueError:
            window_sec = 60.0

        if max_requests <= 0 or window_sec <= 0:
            return True, 0

        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            q = self._hits[client_key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= max_requests:
                retry_after = max(1, int(window_sec - (now - q[0])) + 1)
                return False, retry_after
            q.append(now)
            return True, 0


upload_rate_limiter = SlidingWindowRateLimiter()

_sem_lock = threading.Lock()
_sem_capacity: int = 0
_sem_instance: threading.BoundedSemaphore | None = None


def _get_inference_semaphore() -> tuple[threading.BoundedSemaphore, float]:
    global _sem_capacity, _sem_instance
    raw_cap = os.getenv("OILTRACE_MAX_CONCURRENT_INFERENCE", "1").strip()
    raw_timeout = os.getenv("OILTRACE_INFERENCE_QUEUE_TIMEOUT_SEC", "5.0").strip()
    try:
        cap = max(1, int(raw_cap))
    except ValueError:
        cap = 1
    try:
        timeout = max(0.05, float(raw_timeout))
    except ValueError:
        timeout = 5.0

    with _sem_lock:
        if _sem_instance is None or _sem_capacity != cap:
            _sem_instance = threading.BoundedSemaphore(cap)
            _sem_capacity = cap
        return _sem_instance, timeout


@contextmanager
def acquire_inference_slot():
    """Bound concurrent CPU inference executions to protect worker memory and responsiveness."""
    sem, timeout = _get_inference_semaphore()
    acquired = sem.acquire(timeout=timeout)
    if not acquired:
        raise ValidationSecurityError(
            503,
            "Detection inference engine is busy. Please retry shortly.",
        )
    try:
        yield
    finally:
        sem.release()


class InferenceSlotLease:
    """Thread-safe ownership tracker for an acquired inference semaphore slot."""

    def __init__(self, semaphore: threading.BoundedSemaphore) -> None:
        self._semaphore = semaphore
        self._lock = threading.Lock()
        self._handed_off = False
        self._released = False

    def handoff_to_worker(self) -> bool:
        """Transfer release responsibility from the ASGI middleware to the inference worker."""
        with self._lock:
            if self._released or self._handed_off:
                return False
            self._handed_off = True
            return True

    def release(self) -> None:
        """Release the underlying semaphore slot at most once."""
        with self._lock:
            if self._released:
                return
            self._released = True
        self._semaphore.release()

    def release_unhanded(self) -> None:
        """Release only if worker ownership was never transferred."""
        with self._lock:
            if self._released or self._handed_off:
                return
            self._released = True
        self._semaphore.release()


@asynccontextmanager
async def acquire_inference_slot_async():
    """Non-blocking async admission guard applied before multipart parsing and Pillow decode."""
    sem, timeout = _get_inference_semaphore()
    deadline = time.monotonic() + timeout
    acquired = sem.acquire(blocking=False)
    while not acquired:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValidationSecurityError(
                503,
                "Detection inference engine is busy. Please retry shortly.",
            )
        await asyncio.sleep(min(0.01, remaining))
        acquired = sem.acquire(blocking=False)
    lease = InferenceSlotLease(sem)
    try:
        yield lease
    finally:
        lease.release_unhanded()


def validate_spill_code(spill_id: str) -> str:
    """Validate spill code path parameters to reject malformed or oversized identifiers."""
    clean = str(spill_id).strip()
    if not SPILL_CODE_RE.match(clean):
        raise HTTPException(
            status_code=400,
            detail="Invalid spill identifier format.",
        )
    return clean


def validate_mmsi(mmsi: str) -> str:
    """Validate MMSI path parameter strictly as digits (1-15 characters)."""
    clean = str(mmsi).strip()
    if not MMSI_RE.match(clean):
        raise HTTPException(
            status_code=400,
            detail="Invalid MMSI format: digits only (1-15 characters).",
        )
    return clean


def get_cors_settings() -> dict:
    """Return hardened CORS configuration without wildcards for arbitrary hosted apps."""
    raw_origins = os.getenv("OILTRACE_ALLOWED_ORIGINS", DEFAULT_ALLOWED_ORIGINS)
    origins = [o.strip() for o in raw_origins.split(",") if o.strip()]
    origin_regex = os.getenv("OILTRACE_ALLOWED_ORIGIN_REGEX", DEFAULT_ALLOWED_ORIGIN_REGEX).strip()
    return {
        "allow_origins": origins,
        "allow_origin_regex": origin_regex or None,
        "allow_credentials": False,
        "allow_methods": ["GET", "POST", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization", "X-API-Key", "Accept"],
    }
