from contextlib import asynccontextmanager
import logging
import sys
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.api.routes.spills import router as spills_router
from app.api.routes.attribution import router as attribution_router
from app.api.routes.vessels import router as vessels_router
from app.api.routes.drift import router as drift_router
from app.api.routes.health import router as health_router
from app.api.routes import spill_details
from app.core.security import (
    ValidationSecurityError,
    acquire_inference_slot_async,
    get_client_ip,
    get_cors_settings,
    get_max_upload_bytes,
    get_upload_envelope_limit_bytes,
    upload_rate_limiter,
    verify_optional_upload_api_key,
)
from app.services.ai.inference import get_model, warmup_model

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout
)
logger = logging.getLogger("oiltrace.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Lightweight weights loading and warmup at startup to avoid cold-start latency on first user request
    try:
        get_model()
        logger.info("[STARTUP] YOLO model weights loaded into memory successfully.")
        warmup_model()
    except Exception as e:
        logger.warning("[STARTUP] YOLO model pre-loading deferred: %s", e)
    yield


app = FastAPI(
    title="OILTRACE API",
    description="AI-powered oil spill detection and vessel attribution system",
    version="0.1.0",
    lifespan=lifespan
)


@app.get("/")
def root():
    return {
        "project": "OILTRACE",
        "status": "running"
    }


@app.get("/health")
def health():
    return {"status": "ok"}


# API routers
app.include_router(spills_router)
app.include_router(vessels_router)
app.include_router(drift_router)
app.include_router(attribution_router)
app.include_router(health_router)
app.include_router(spill_details.router)

cors_settings = get_cors_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_settings["allow_origins"],
    allow_origin_regex=cors_settings["allow_origin_regex"],
    allow_credentials=cors_settings["allow_credentials"],
    allow_methods=cors_settings["allow_methods"],
    allow_headers=cors_settings["allow_headers"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


class UploadAdmissionMiddleware:
    """Enforce auth, rate-limit, payload cap, and inference admission before multipart parsing."""

    def __init__(self, app_asgi):
        self.app = app_asgi

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "POST" or scope.get("path") != "/api/spills/detect":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        try:
            verify_optional_upload_api_key(request)
        except HTTPException as exc:
            await JSONResponse({"detail": exc.detail}, status_code=exc.status_code)(scope, receive, send)
            return

        client_ip = get_client_ip(request)
        allowed, retry_after = upload_rate_limiter.check(client_ip)
        if not allowed:
            logger.warning("[DETECT] rate limit exceeded for client=%s", client_ip)
            await JSONResponse(
                {"detail": "Rate limit exceeded for detection uploads. Please retry later."},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )(scope, receive, send)
            return

        max_bytes = get_max_upload_bytes()
        max_envelope = get_upload_envelope_limit_bytes()
        content_length_raw = request.headers.get("content-length")
        if content_length_raw is not None:
            try:
                declared = int(content_length_raw)
            except ValueError:
                await JSONResponse({"detail": "Invalid Content-Length header."}, status_code=400)(scope, receive, send)
                return
            if declared > max_envelope:
                await JSONResponse(
                    {"detail": f"File exceeds maximum allowed upload size of {max_bytes} bytes."},
                    status_code=413,
                )(scope, receive, send)
                return

        request.state.upload_guard_applied = True
        received_bytes = 0
        overflowed = False
        response_started = False

        async def bounded_receive():
            nonlocal received_bytes, overflowed
            message = await receive()
            if message.get("type") == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > max_envelope:
                    overflowed = True
                    raise ValidationSecurityError(
                        413,
                        f"File exceeds maximum allowed upload size of {max_bytes} bytes.",
                    )
            return message

        async def guarded_send(message):
            nonlocal response_started
            if overflowed:
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            async with acquire_inference_slot_async() as slot_lease:
                request.state.inference_slot_lease = slot_lease
                await self.app(scope, bounded_receive, guarded_send)
        except ValidationSecurityError as sec_err:
            if not response_started:
                headers = {"Retry-After": "5"} if sec_err.status_code == 503 else None
                await JSONResponse(
                    {"detail": sec_err.detail},
                    status_code=sec_err.status_code,
                    headers=headers,
                )(scope, receive, send)
            return

        if overflowed and not response_started:
            await JSONResponse(
                {"detail": f"File exceeds maximum allowed upload size of {max_bytes} bytes."},
                status_code=413,
            )(scope, receive, send)


app.add_middleware(UploadAdmissionMiddleware)
