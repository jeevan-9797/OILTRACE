import gc
import logging
import os
import tempfile
import time
import uuid
from collections import Counter
from datetime import datetime, timezone

from postgrest.exceptions import APIError

from app.core.database import supabase
from app.core.db_utils import (
    _is_missing_column_error,
    fetch_all_paginated,
    fetch_vessel_positions_window,
    fetch_weather_window,
)
from app.core.investigation_context import (
    InvestigationMode,
    LIVE_AIS_PROVIDER_CONFIGURED,
    LIVE_ENV_PROVIDER_CONFIGURED,
    SYNTHETIC_AIS_SOURCES,
    SYNTHETIC_ENV_SOURCES,
    resolve_investigation_context,
)
from app.services.ai.inference import run_inference
from app.services.demo_scenario_service import get_demo_scenario, has_demo_scenario
from app.api.routes.drift import generate_drift_for_spill
from app.api.routes.attribution import calculate_attribution_for_spill
from app.services.georeferencing.dartis import (
    get_image_metadata,
    pixel_to_geo,
    polygon_pixels_to_geo,
    calculate_polygon_area_km2,
)

logger = logging.getLogger("oiltrace.detection")

PERSIST_BATCH_RPC = "persist_spill_detection_batch"


class PersistenceOutcomeUncertain(RuntimeError):
    """The batch may have committed. Do not replay it."""


def _validate_batch_rows(rows, submitted, identity_fields):
    if not isinstance(rows, list) or len(rows) != len(submitted):
        raise PersistenceOutcomeUncertain("RPC result has an unexpected row count")
    ids = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            raise PersistenceOutcomeUncertain("RPC result is missing a row ID")
        ids.add(row["id"])
    if len(ids) != len(rows):
        raise PersistenceOutcomeUncertain("RPC result contains duplicate row IDs")
    if Counter(tuple(str(row.get(key)) for key in identity_fields) for row in rows) != Counter(
        tuple(str(row[key]) for key in identity_fields) for row in submitted
    ):
        raise PersistenceOutcomeUncertain("RPC result does not identify the submitted rows")


def get_or_create_satellite_image(
    image_name: str,
    metadata: dict
):
    """
    Find an active verified satellite_images record for this DARTIS image.
    If only a legacy_transposed_geo record exists (or none exists), create a new
    verified record and preserve the legacy record cleanly for traceability.
    """
    try:
        response = (
            supabase
            .table("satellite_images")
            .select("id, geo_correction_status")
            .eq("local_path", image_name)
            .limit(10)
            .execute()
        )
    except Exception as lookup_err:
        if not _is_missing_column_error(lookup_err):
            raise
        response = (
            supabase
            .table("satellite_images")
            .select("id")
            .eq("local_path", image_name)
            .limit(1)
            .execute()
        )

    legacy_image_ids: list[str] = []
    if response.data:
        for row in response.data:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            if row.get("geo_correction_status") == "legacy_transposed_geo":
                legacy_image_ids.append(row["id"])
            else:
                return row["id"]

    # ---------------------------------------------------------
    # Create satellite_images record
    # ---------------------------------------------------------

    # Calculate approximate geographic center from the DARTIS corners.
    latitude = (
        metadata["ul"][1]
        + metadata["ur"][1]
        + metadata["br"][1]
        + metadata["bl"][1]
    ) / 4

    longitude = (
        metadata["ul"][0]
        + metadata["ur"][0]
        + metadata["br"][0]
        + metadata["bl"][0]
    ) / 4

    acquired_at = metadata.get("acquired_at")
    acquisition_verified = bool(metadata.get("acquisition_time_verified", False))
    acquisition_source = metadata.get("acquisition_time_source", "unknown")
    metadata_source = metadata.get(
        "metadata_source",
        "Backend/data/image_geospatial_metadata.csv",
    )
    geo_status = "verified_reprocessed" if legacy_image_ids else "verified_new"

    meta_payload = {
        "dataset": "DARTIS",
        "acquisition_time_verified": acquisition_verified,
        "acquisition_time_source": acquisition_source,
        "metadata_source": metadata_source,
        "geo_correction_status": geo_status,
        "image_width": metadata["width"],
        "image_height": metadata["height"],
        "ul": metadata["ul"],
        "ur": metadata["ur"],
        "br": metadata["br"],
        "bl": metadata["bl"],
    }
    if legacy_image_ids:
        meta_payload["supersedes_legacy_image_ids"] = legacy_image_ids

    new_image = {
        "provider": "DARTIS / Copernicus / ESA",
        "satellite": "Sentinel-1A",
        "sensor": "SAR (C-Band Synthetic Aperture Radar)",
        "acquired_at": acquired_at,
        "acquisition_time_verified": acquisition_verified,
        "acquisition_time_source": acquisition_source,
        "metadata_source": metadata_source,
        "geo_correction_status": geo_status,
        "latitude": latitude,
        "longitude": longitude,
        "image_url": None,
        "local_path": image_name,
        "metadata": meta_payload,
    }

    try:
        try:
            inserted = (
                supabase
                .table("satellite_images")
                .insert(new_image)
                .execute()
            )
        except Exception as schema_err:
            if not _is_missing_column_error(schema_err):
                raise
            legacy_image = {
                k: v for k, v in new_image.items()
                if k not in (
                    "acquisition_time_verified",
                    "acquisition_time_source",
                    "metadata_source",
                    "geo_correction_status",
                )
            }
            inserted = (
                supabase
                .table("satellite_images")
                .insert(legacy_image)
                .execute()
            )
    except Exception as create_error:
        existing = (
            supabase
            .table("satellite_images")
            .select("id")
            .eq("local_path", image_name)
            .limit(1)
            .execute()
        )
        if existing.data:
            return existing.data[0]["id"]
        raise RuntimeError(
            f"Failed to create satellite_images record for {image_name}: {create_error}"
        ) from create_error

    if not inserted.data:
        raise RuntimeError(
            f"Failed to create satellite_images record for {image_name}: "
            "the database returned no inserted record"
        )

    new_id = inserted.data[0]["id"]
    if legacy_image_ids:
        try:
            for old_id in legacy_image_ids:
                (
                    supabase
                    .table("satellite_images")
                    .update({"superseded_by_image_id": new_id})
                    .eq("id", old_id)
                    .execute()
                )
        except Exception as link_err:
            logger.debug("[DETECT] Could not link superseded legacy image %s: %s", legacy_image_ids, link_err)

    return new_id


def detect_spill(
    image_bytes: bytes,
    image_name: str,
    mode: str | None = None,
    reference_time: str | None = None,
    estimated_release_time: str | None = None,
):
    """
    Complete oil-spill detection pipeline.

    Flow:

        Uploaded image
            ↓
        DARTIS metadata
            ↓
        YOLO inference
            ↓
        Pixel coordinates
            ↓
        Geographic coordinates
            ↓
        Area in km²
            ↓
        ai_detections
            ↓
        spills
            ↓
        environmental drift prediction
    """

    temp_path = None
    pipeline_started = time.perf_counter()

    def log_stage(stage: str, started: float):
        logger.info(
            "[TIMING] %s: %.2fs",
            stage,
            time.perf_counter() - started,
        )

    try:

        # =====================================================
        # 1. Get DARTIS geospatial metadata
        # =====================================================

        stage_started = time.perf_counter()
        metadata = get_image_metadata(
            image_name
        )
        log_stage("metadata lookup", stage_started)

        width = metadata["width"]
        height = metadata["height"]

        corners = {
            "ul": metadata["ul"],
            "ur": metadata["ur"],
            "br": metadata["br"],
            "bl": metadata["bl"],
        }

        ctx = resolve_investigation_context(
            mode=mode,
            image_name=image_name,
            metadata=metadata,
            reference_time=reference_time,
            estimated_release_time=estimated_release_time,
        )

        # =====================================================
        # 2. Get/create satellite image record
        # =====================================================

        stage_started = time.perf_counter()
        satellite_image_id = (
            get_or_create_satellite_image(
                image_name,
                metadata
            )
        )
        log_stage("satellite image lookup/create", stage_started)

        # =====================================================
        # 3. Save uploaded image temporarily (safe suffix only)
        # =====================================================

        stage_started = time.perf_counter()
        _, raw_ext = os.path.splitext(image_name)
        safe_suffix = raw_ext.lower() if raw_ext.lower() in (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp") else ".jpg"
        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=safe_suffix
        ) as temp_file:

            temp_file.write(
                image_bytes
            )

            temp_path = temp_file.name
        log_stage("image_preprocessing", stage_started)

        # =====================================================
        # 4. Run YOLO inference
        # =====================================================

        stage_started = time.perf_counter()
        result = run_inference(
            temp_path
        )
        log_stage("YOLO inference and result processing", stage_started)

        ai_rows = []
        spill_rows = []
        geographic_detections = []

        # =====================================================
        # 5. Process every YOLO detection
        # =====================================================

        stage_started = time.perf_counter()
        for index, detection in enumerate(
            result["detections"]
        ):

            confidence = detection[
                "confidence"
            ]

            bbox = detection[
                "bbox"
            ]

            centroid_pixels = detection[
                "centroid"
            ]

            polygon_pixels = detection[
                "polygon"
            ]

            area_pixels = detection[
                "area_pixels"
            ]

            # -------------------------------------------------
            # Pixel centroid → geographic centroid
            # -------------------------------------------------

            centroid_geo = pixel_to_geo(
                x=centroid_pixels[0],
                y=centroid_pixels[1],
                width=width,
                height=height,
                corners=corners,
            )

            # -------------------------------------------------
            # Pixel polygon → geographic polygon
            # -------------------------------------------------

            polygon_geo = polygon_pixels_to_geo(
                polygon=polygon_pixels,
                width=width,
                height=height,
                corners=corners,
            )

            # -------------------------------------------------
            # Geographic area
            # -------------------------------------------------

            area_km2 = calculate_polygon_area_km2(
                polygon_geo
            )

            # =================================================
            # 6. Prepare ai_detections row
            # =================================================

            ai_rows.append({

                "satellite_image_id":
                    satellite_image_id,

                "detection_index":
                    index,

                "confidence":
                    confidence,

                "bbox":
                    bbox,

                "centroid_pixels":
                    centroid_pixels,

                "polygon_pixels":
                    polygon_pixels,

                "area_pixels":
                    area_pixels,

                "model_source":
                    "YOLO",
            })

            # =================================================
            # 7. Convert polygon to GeoJSON
            # =================================================

            geojson_polygon = None

            if polygon_geo:

                coordinates = [
                    [
                        point[1],  # longitude
                        point[0],  # latitude
                    ]
                    for point in polygon_geo
                ]

                # GeoJSON polygon must be closed
                if coordinates:

                    if coordinates[0] != coordinates[-1]:

                        coordinates.append(
                            coordinates[0]
                        )

                geojson_polygon = {
                    "type": "Polygon",

                    "coordinates": [
                        coordinates
                    ],
                }

            # =================================================
            # 8. Create spill record
            # =================================================

            spill_code = (
                f"SP-AI-"
                f"{uuid.uuid4().hex[:8].upper()}"
            )

            detected_at = ctx.processed_at.isoformat()
            estimated_origin_at_iso = (
                ctx.estimated_release_time.isoformat()
                if ctx.estimated_release_time is not None
                else None
            )

            spill_rows.append({

                "spill_code":
                    spill_code,

                "detected":
                    True,

                "confidence":
                    confidence,

                "area_km2":
                    area_km2,

                "centroid_latitude":
                    centroid_geo[0],

                "centroid_longitude":
                    centroid_geo[1],

                "polygon":
                    geojson_polygon,

                "detected_at":
                    detected_at,

                "estimated_origin_at":
                    estimated_origin_at_iso,

                "estimated_age_hours":
                    None,

                "status":
                    "detected",

                "source_image_id":
                    satellite_image_id,

                "investigation_mode":
                    ctx.investigation_mode.value,

                "reference_time":
                    ctx.reference_time.isoformat() if ctx.reference_time is not None else None,

                "reference_time_source":
                    ctx.reference_time_source,

                "processed_at":
                    detected_at,

                "data_provenance": {
                    "investigation_id": ctx.investigation_id,
                    "sar": ctx.metadata_source,
                    "ais": ctx.ais_data_source,
                    "environment": ctx.environment_data_source,
                    "scenario_id": ctx.scenario_id,
                },

                "warnings":
                    list(ctx.warnings),

                "geo_correction_status":
                    "verified_new",

                "investigation_lifecycle":
                    "active",
            })

            # =================================================
            # 9. Prepare API response
            # =================================================

            geographic_detections.append({

                "spill_code":
                    spill_code,

                "detected_at":
                    detected_at,

                "confidence":
                    confidence,

                "bbox":
                    bbox,

                "centroid_pixels":
                    centroid_pixels,

                "centroid":
                    centroid_geo,

                "area_pixels":
                    area_pixels,

                "area_km2":
                    area_km2,

                "polygon_pixels":
                    polygon_pixels,

                "polygon":
                    polygon_geo,
            })
        log_stage("spill_processing", stage_started)

        # =====================================================
        # 10–11. Persist ai_detections + spills
        #        Prefer atomic PostgreSQL RPC `persist_spill_detection_batch`;
        #        fall back cleanly to two-step insert + compensating delete
        #        if the RPC is not yet deployed or mocked in tests.
        # =====================================================

        logger.info("[DETECT] Supabase operations started")

        stage_started = time.perf_counter()
        inserted_ai_ids = []
        inserted_spills = []
        persistence_status = "complete"
        persistence_mechanism = "two_step_compensating_cleanup"
        persistence_warnings = []

        used_atomic_rpc = False
        if ai_rows or spill_rows:
            if not satellite_image_id:
                raise RuntimeError("Cannot persist ai_detections without a valid satellite_image_id")
            try:
                rpc_response = (
                    supabase
                    .rpc(
                        PERSIST_BATCH_RPC,
                        {
                            "p_ai_rows": ai_rows,
                            "p_spill_rows": spill_rows,
                        },
                    )
                    .execute()
                )
            except APIError as rpc_err:
                # PGRST202 is a pre-execution schema-cache lookup failure.
                signature = f"public.{PERSIST_BATCH_RPC}(p_ai_rows, p_spill_rows)"
                expected_messages = (
                    f"Could not find the function {signature} in the schema cache",
                    f"Could not find the {signature} function in the schema cache",
                )
                if not isinstance(rpc_err.code, str) or len(rpc_err.code) < 5:
                    raise PersistenceOutcomeUncertain("RPC gateway response was unverifiable") from rpc_err
                if rpc_err.code != "PGRST202" or rpc_err.message not in expected_messages:
                    raise
                logger.warning("[DETECT] Batch RPC unavailable in schema cache; using legacy inserts")
            except Exception as rpc_err:
                raise PersistenceOutcomeUncertain("RPC did not return a verifiable response") from rpc_err
            else:
                rpc_data = getattr(rpc_response, "data", None)
                if not isinstance(rpc_data, dict):
                    raise PersistenceOutcomeUncertain("RPC result is not an object")
                returned_ai = rpc_data.get("ai_detections")
                returned_spills = rpc_data.get("spills")
                _validate_batch_rows(returned_ai, ai_rows, ("satellite_image_id", "detection_index"))
                _validate_batch_rows(
                    returned_spills, spill_rows, ("spill_code", "source_image_id")
                )
                inserted_ai_ids = [row["id"] for row in returned_ai]
                inserted_spills = returned_spills
                used_atomic_rpc = True
                persistence_mechanism = "atomic_rpc"

        if not used_atomic_rpc:
            if ai_rows:
                if not satellite_image_id:
                    raise RuntimeError("Cannot persist ai_detections without a valid satellite_image_id")

                ai_insert_response = (
                    supabase
                    .table("ai_detections")
                    .insert(ai_rows)
                    .execute()
                )

                if not ai_insert_response.data:
                    raise RuntimeError("Failed to save AI detections")

                inserted_ai_ids = [
                    row.get("id")
                    for row in ai_insert_response.data
                    if isinstance(row, dict) and row.get("id") is not None
                ]

            if spill_rows:
                try:
                    try:
                        spill_insert_response = (
                            supabase
                            .table("spills")
                            .insert(spill_rows)
                            .execute()
                        )
                    except Exception as spill_schema_err:
                        if not _is_missing_column_error(spill_schema_err):
                            raise
                        persistence_status = "legacy_schema_fallback"
                        persistence_mechanism = "legacy_schema_two_step"
                        persistence_warnings.append(
                            "Database spills table lacks Phase 2 provenance columns; persisted legacy columns only."
                        )
                        legacy_spill_rows = [
                            {
                                k: v for k, v in row.items()
                                if k not in (
                                    "investigation_mode",
                                    "reference_time",
                                    "reference_time_source",
                                    "processed_at",
                                    "data_provenance",
                                    "warnings",
                                    "geo_correction_status",
                                    "investigation_lifecycle",
                                )
                            }
                            for row in spill_rows
                        ]
                        spill_insert_response = (
                            supabase
                            .table("spills")
                            .insert(legacy_spill_rows)
                            .execute()
                        )

                    inserted_spills = spill_insert_response.data or []

                    if not inserted_spills:
                        raise RuntimeError("Failed to save spill records")
                except Exception as spill_err:
                    if inserted_ai_ids:
                        try:
                            (
                                supabase
                                .table("ai_detections")
                                .delete()
                                .in_("id", inserted_ai_ids)
                                .execute()
                            )
                            logger.warning(
                                "[DETECT] Compensating cleanup removed %d ai_detections after spill insert failure",
                                len(inserted_ai_ids),
                            )
                        except Exception as cleanup_err:
                            logger.error(
                                "[DETECT] Compensating cleanup failed for ai_detections %s: %s",
                                inserted_ai_ids,
                                cleanup_err,
                            )
                    raise spill_err
        log_stage("AI and spill database inserts", stage_started)

        # =====================================================
        # 12. Generate drift + attribution for each new spill
        # =====================================================

        drift_results = []
        attribution_results = []

        # Per-request shared data: fetch weather and AIS data once for all spills in this request
        shared_weather_records = None
        shared_vessel_positions = None
        shared_vessel_names = None
        shared_vessel_details = None

        demo_scenario_missing = False
        non_synthetic_ais_count = 0
        non_synthetic_env_count = 0

        if inserted_spills:
            if ctx.investigation_mode == InvestigationMode.DEMO:
                scenario = get_demo_scenario(image_name, reference_time=ctx.reference_time)
                if scenario is not None:
                    shared_weather_records = scenario["environment_records"]
                    shared_vessel_positions = scenario["vessel_positions"]
                    shared_vessel_names = scenario["vessel_names"]
                    shared_vessel_details = scenario["vessel_details"]
                else:
                    demo_scenario_missing = True
                    shared_weather_records = []
                    shared_vessel_positions = {}
                    shared_vessel_names = {}
                    shared_vessel_details = {}
            elif ctx.reference_time is None:
                # Historical investigation without verified acquisition or explicit reference time:
                # skip temporal AIS/environmental correlation rather than fabricating timestamps.
                shared_weather_records = []
                shared_vessel_positions = {}
                shared_vessel_names = {}
                shared_vessel_details = {}
            else:
                try:
                    raw_weather = fetch_weather_window(
                        supabase,
                        reference_time=ctx.reference_time,
                        window_hours=39.0,
                    )
                    shared_weather_records = [
                        w for w in raw_weather
                        if str(w.get("source") or "").strip().lower() not in SYNTHETIC_ENV_SOURCES
                    ]
                    non_synthetic_env_count = len(shared_weather_records)
                except Exception as w_err:
                    logger.warning("[DETECT] Failed to pre-fetch shared weather data: %s", w_err)
                    shared_weather_records = []

                try:
                    raw_positions = fetch_vessel_positions_window(
                        supabase,
                        reference_time=ctx.reference_time,
                        window_hours=24.0,
                    )
                    filtered_positions = [
                        p for p in raw_positions
                        if str(p.get("source") or "").strip().lower() not in SYNTHETIC_AIS_SOURCES
                    ]
                    non_synthetic_ais_count = len(filtered_positions)
                    if filtered_positions:
                        grouped_positions = {}
                        for pos in filtered_positions:
                            mmsi = str(pos["mmsi"])
                            if mmsi not in grouped_positions:
                                grouped_positions[mmsi] = []
                            grouped_positions[mmsi].append(pos)
                        shared_vessel_positions = grouped_positions

                        mmsis = list(grouped_positions.keys())
                        vessels_rows = fetch_all_paginated(
                            lambda: (
                                supabase
                                .table("vessels")
                                .select("mmsi, name, vessel_type, flag")
                                .in_("mmsi", mmsis)
                                .order("mmsi")
                            )
                        )
                        vessels_resp = type("VResp", (), {"data": vessels_rows})()
                        shared_vessel_names = {
                            str(v["mmsi"]): (v.get("name") or "UNKNOWN VESSEL")
                            for v in (vessels_resp.data or [])
                        }
                        shared_vessel_details = {
                            str(v["mmsi"]): v
                            for v in (vessels_resp.data or [])
                        }
                    else:
                        shared_vessel_positions = {}
                        shared_vessel_names = {}
                        shared_vessel_details = {}
                except Exception as v_err:
                    logger.warning("[DETECT] Failed to pre-fetch shared vessel data: %s", v_err)
                    shared_vessel_positions = {}
                    shared_vessel_names = {}
                    shared_vessel_details = {}

        all_drift_points = []
        all_attribution_rows = []

        for spill in inserted_spills:

            spill_uuid = spill["id"]
            spill_code = spill["spill_code"]

            # -------------------------------------------------
            # Generate environmental drift
            # -------------------------------------------------

            try:
                stage_started = time.perf_counter()
                # In-memory data reuse: pass spill record, is_new_spill=True, and shared weather records
                # Batch writes: pass save_to_db=False to batch insert all points after loop
                generated_points, drift_status, coverage_details = (
                    generate_drift_for_spill(
                        spill_uuid,
                        spill_record=spill,
                        is_new_spill=True,
                        environment_records=shared_weather_records,
                        save_to_db=False,
                        return_details=True,
                        investigation_context=ctx,
                    )
                )
                if generated_points:
                    all_drift_points.extend(generated_points)

                drift_results.append({
                    "spill_id": spill_code,
                    "status": drift_status,
                    "points": len(generated_points),
                    "environmental_coverage": (drift_status == "normal"),
                    "coverage_details": coverage_details
                })
                log_stage("drift", stage_started)

            except Exception as drift_error:

                logger.warning(
                    "[DETECT] drift calculation failed for spill %s: %s",
                    spill_code,
                    drift_error
                )

                drift_results.append({

                    "spill_id":
                        spill_code,

                    "status":
                        "failed",

                    "error":
                        str(drift_error)
                })

                # Don't calculate attribution if
                # drift generation failed.
                continue

            # -------------------------------------------------
            # Calculate vessel attribution
            # -------------------------------------------------

            try:
                stage_started = time.perf_counter()
                # In-memory data reuse: pass spill record, generated drift points, and shared vessel data
                # Batch writes: pass save_to_db=False and return_db_rows=True to batch upsert all rows after loop
                candidates, attr_rows = (
                    calculate_attribution_for_spill(
                        spill_uuid,
                        spill_record=spill,
                        drift_points=generated_points,
                        vessel_positions=shared_vessel_positions,
                        vessel_names=shared_vessel_names,
                        save_to_db=False,
                        return_db_rows=True,
                        vessel_details=shared_vessel_details,
                        investigation_context=ctx,
                    )
                )
                if attr_rows:
                    all_attribution_rows.extend(attr_rows)

                if candidates:
                    attr_item_status = (
                        "synthetic_demo_calculated"
                        if ctx.investigation_mode == InvestigationMode.DEMO
                        else "calculated"
                    )
                elif demo_scenario_missing:
                    attr_item_status = "no_configured_demo_scenario"
                elif ctx.reference_time is None:
                    attr_item_status = "skipped_unknown_reference_time"
                elif (
                    ctx.investigation_mode == InvestigationMode.LIVE
                    and not LIVE_AIS_PROVIDER_CONFIGURED
                    and non_synthetic_ais_count == 0
                ):
                    attr_item_status = "live_ais_unavailable"
                else:
                    attr_item_status = "no_eligible_vessels"

                attribution_results.append({

                    "spill_id":
                        spill_code,

                    "status":
                        attr_item_status,

                    "candidates":
                        candidates
                })
                log_stage(f"attribution calculation ({spill_code})", stage_started)

            except Exception as attribution_error:

                logger.warning(
                    "[DETECT] attribution calculation failed for spill %s: %s",
                    spill_code,
                    attribution_error
                )

                attribution_results.append({

                    "spill_id":
                        spill_code,

                    "status":
                        "failed",

                    "error":
                        str(attribution_error)
                })

        # =====================================================
        # Batch bulk database writes for drift points & attribution
        # =====================================================

        if all_drift_points:
            stage_started = time.perf_counter()
            try:
                (
                    supabase
                    .table("spill_drift_points")
                    .insert(all_drift_points)
                    .execute()
                )
                log_stage(f"bulk drift points insert ({len(all_drift_points)} points)", stage_started)
            except Exception as b_drift_err:
                logger.warning("[DETECT] Failed to bulk insert drift points: %s", b_drift_err)
                persistence_status = "partial_write_drift_failed"
                persistence_warnings.append(
                    f"Spills were persisted, but drift trajectory insert failed: {b_drift_err}"
                )

        if all_attribution_rows:
            stage_started = time.perf_counter()
            try:
                (
                    supabase
                    .table("attribution_scores")
                    .upsert(
                        all_attribution_rows,
                        on_conflict="spill_id,mmsi"
                    )
                    .execute()
                )
                log_stage(f"bulk attribution scores upsert ({len(all_attribution_rows)} rows)", stage_started)
            except Exception as b_attr_err:
                logger.warning("[DETECT] Failed to bulk upsert attribution scores: %s", b_attr_err)
                persistence_status = (
                    "partial_write_drift_and_attribution_failed"
                    if persistence_status == "partial_write_drift_failed"
                    else "partial_write_attribution_failed"
                )
                persistence_warnings.append(
                    f"Spills were persisted, but attribution score upsert failed: {b_attr_err}"
                )

        logger.info(
            "[DETECT] Supabase operations completed: %d spill(s) processed",
            len(inserted_spills)
        )
        log_stage("total detection pipeline", pipeline_started)

        # =====================================================
        # 13. Return complete pipeline response
        # =====================================================

        if not inserted_spills:
            summary_ais_status = "not_applicable_no_spill"
            summary_env_status = "not_applicable_no_spill"
        else:
            if attribution_results:
                summary_ais_status = attribution_results[0].get("status", "no_eligible_vessels")
            else:
                summary_ais_status = "no_eligible_vessels"

            if drift_results:
                summary_env_status = drift_results[0].get("status", "degraded_no_environment")
                if (
                    ctx.investigation_mode == InvestigationMode.LIVE
                    and not LIVE_ENV_PROVIDER_CONFIGURED
                    and non_synthetic_env_count == 0
                    and summary_env_status == "degraded_no_environment"
                ):
                    summary_env_status = "live_environment_unavailable"
            else:
                summary_env_status = "degraded_no_environment"

        provenance_payload = ctx.to_provenance_dict(
            ais_status=summary_ais_status,
            environmental_status=summary_env_status,
        )

        return {

            "image":
                image_name,

            "satellite_image_id":
                satellite_image_id,

            "image_width":
                width,

            "image_height":
                height,

            "detected_at":
                (inserted_spills[0].get("detected_at")
                 if len(inserted_spills) == 1 else ctx.processed_at.isoformat()),

            "acquired_at":
                provenance_payload["acquisition_time"],

            "acquisition_time_verified":
                provenance_payload["acquisition_time_verified"],

            "processed_at":
                provenance_payload["processed_at"],

            "investigation_id":
                provenance_payload["investigation_id"],

            "investigation_mode":
                provenance_payload["investigation_mode"],

            "reference_time":
                provenance_payload["reference_time"],

            "reference_time_source":
                provenance_payload["reference_time_source"],

            "ais_status":
                summary_ais_status,

            "environmental_status":
                summary_env_status,

            "data_provenance":
                provenance_payload["data_provenance"],

            "scenario_id":
                ctx.scenario_id,

            "persistence_status":
                persistence_status,

            "persistence_mechanism":
                persistence_mechanism,

            "is_simulated":
                provenance_payload["is_simulated"],

            "warnings":
                provenance_payload["warnings"] + persistence_warnings,

            "detections":
                geographic_detections,

            "spills_created":
                len(inserted_spills),

            "drift":
                drift_results,

            "attribution":
                attribution_results
        }

    finally:

        # =====================================================
        # Delete temporary uploaded image and free memory
        # =====================================================

        if (
            temp_path
            and os.path.exists(temp_path)
        ):
            try:
                os.remove(temp_path)
            except OSError:
                pass
