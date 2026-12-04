from contextlib import asynccontextmanager
import logging
import sys
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from app.api.routes.spills import router as spills_router
from app.api.routes.attribution import router as attribution_router
from app.api.routes.vessels import router as vessels_router
from app.api.routes.drift import router as drift_router
from app.api.routes.health import router as health_router
from app.api.routes import spill_details
from app.core.security import get_cors_settings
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
