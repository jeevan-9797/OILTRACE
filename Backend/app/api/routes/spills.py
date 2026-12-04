import logging
import threading
import time
import traceback
from fastapi import APIRouter, UploadFile, File, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from app.core.security import (
    ValidationSecurityError,
    acquire_inference_slot,
    get_client_ip,
    new_error_ref,
    read_upload_with_limit,
    sanitize_upload_filename,
    upload_rate_limiter,
    validate_and_decode_image,
    verify_optional_upload_api_key,
)
from app.services.spill_detection_service import PersistenceOutcomeUncertain, detect_spill

logger = logging.getLogger("oiltrace.detect")

router = APIRouter(
    prefix="/api/spills",
    tags=["Spills"]
)


@router.post("/detect")
async def detect_oil_spill(
    request: Request,
    image: UploadFile = File(...),
    mode: str | None = Query(
        default=None,
        description="Investigation mode: demo, historical, or live (defaults to live)"
    ),
    reference_time: str | None = Query(
        default=None,
        description="Optional ISO-8601 event reference timestamp (UTC or offset)"
    ),
):
    endpoint_started = time.perf_counter()
    guard_applied = bool(getattr(request.state, "upload_guard_applied", False))
    if not guard_applied:
        verify_optional_upload_api_key(request)

        client_ip = get_client_ip(request)
        allowed, retry_after = upload_rate_limiter.check(client_ip)
        if not allowed:
            logger.warning("[DETECT] rate limit exceeded for client=%s", client_ip)
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded for detection uploads. Please retry later.",
                headers={"Retry-After": str(retry_after)},
            )

    logger.info(
        "[DETECT] request received: content_type=%s",
        getattr(image, "content_type", None)
    )

    if not image or not image.filename:
        logger.warning("[DETECT] validation failed: No image file provided")
        raise HTTPException(
            status_code=400,
            detail="No image file provided"
        )

    try:
        clean_filename, safe_ext = sanitize_upload_filename(image.filename)
        image_read_started = time.perf_counter()
        image_bytes = await read_upload_with_limit(
            image,
            content_length_header=request.headers.get("content-length"),
        )
        logger.info("[DETECT] image received (%d bytes)", len(image_bytes))
        logger.info(
            "[TIMING] image_load: %.2fs",
            time.perf_counter() - image_read_started,
        )
        validate_and_decode_image(image_bytes, safe_ext)
    except ValidationSecurityError as sec_err:
        logger.warning("[DETECT] security validation failed (%d): %s", sec_err.status_code, sec_err.detail)
        raise HTTPException(status_code=sec_err.status_code, detail=sec_err.detail)
    except Exception as read_err:
        err_ref = new_error_ref()
        logger.error(
            "[DETECT] Failed to read uploaded image bytes [%s]: %s\n%s",
            err_ref,
            read_err,
            traceback.format_exc()
        )
        raise HTTPException(
            status_code=400,
            detail=f"Failed to read uploaded image (ref: {err_ref})"
        )
    finally:
        try:
            await image.close()
        except Exception:
            pass

    slot_lease = getattr(request.state, "inference_slot_lease", None)
    handed_off = slot_lease.handoff_to_worker() if slot_lease is not None else False
    worker_state_lock = threading.Lock()
    worker_started = False
    abandoned_before_start = False

    def _execute_detection_sync():
        nonlocal worker_started
        with worker_state_lock:
            if abandoned_before_start:
                return None
            worker_started = True

        try:
            if handed_off or guard_applied:
                return detect_spill(
                    image_bytes,
                    clean_filename,
                    mode=mode,
                    reference_time=reference_time,
                )
            with acquire_inference_slot():
                return detect_spill(
                    image_bytes,
                    clean_filename,
                    mode=mode,
                    reference_time=reference_time,
                )
        finally:
            if handed_off and slot_lease is not None:
                slot_lease.release()

    try:
        try:
            result = await run_in_threadpool(_execute_detection_sync)
        except BaseException:
            release_now = False
            with worker_state_lock:
                abandoned_before_start = True
                release_now = not worker_started
            if release_now and handed_off and slot_lease is not None:
                slot_lease.release()
            raise
        del image_bytes
        logger.info(
            "[DETECT] response ready: %d detection(s), %d spill(s) created for %s",
            len(result.get("detections", [])),
            result.get("spills_created", 0),
            clean_filename
        )
        logger.info(
            "[TIMING] total: %.2fs",
            time.perf_counter() - endpoint_started,
        )
        return result
    except PersistenceOutcomeUncertain as exc:
        err_ref = new_error_ref()
        logger.error("[DETECT] Persistence outcome uncertain [%s]", err_ref, exc_info=True)
        raise HTTPException(
            status_code=502,
            detail=f"Persistence could not be verified and records may have been saved. "
                   f"Check existing investigations before retrying (ref: {err_ref}).",
        ) from exc
    except ValidationSecurityError as sec_err:
        headers = {"Retry-After": "5"} if sec_err.status_code == 503 else None
        raise HTTPException(status_code=sec_err.status_code, detail=sec_err.detail, headers=headers)
    except ValueError as e:
        logger.warning(
            "[DETECT] Validation/Value error: %s\n%s",
            e,
            traceback.format_exc()
        )
        raise HTTPException(
            status_code=400,
            detail=str(e)
        )
    except Exception as e:
        err_ref = new_error_ref()
        logger.error(
            "[DETECT] Pipeline execution error [%s]: %s\n%s",
            err_ref,
            e,
            traceback.format_exc()
        )
        raise HTTPException(
            status_code=500,
            detail=f"Detection pipeline failed (ref: {err_ref})"
        )
