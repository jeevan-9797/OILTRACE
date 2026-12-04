from fastapi import APIRouter, HTTPException, Path, Query

from app.core.database import supabase
from app.core.db_utils import (
    fetch_all_paginated,
    fetch_satellite_image_by_id,
    fetch_spill_by_code,
    fetch_weather_window,
)
from app.core.timeutil import parse_timestamp
from app.core.investigation_context import (
    InvestigationMode,
    reconstruct_investigation_context_from_spill,
)
from app.core.security import validate_spill_code
from app.services.demo_scenario_service import get_demo_scenario_by_id
from app.api.routes.drift import (
    ENVIRONMENT_COVERAGE_THRESHOLD_KM,
    ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS,
    _build_coverage_details,
    _has_usable_velocity_data,
    get_nearest_environment,
)
from app.api.routes.attribution import (
    calculate_attribution_for_spill
)

router = APIRouter(
    prefix="/api",
    tags=["Spill Details"]
)


@router.get(
    "/spills/{spill_id}",
    summary="Get complete spill information"
)
def get_spill_details(
    spill_id: str = Path(
        ...,
        description="Spill code",
        example="SP-AI-2B609F84"
    ),
    mode: str | None = Query(
        default=None,
        description="Optional investigation mode: demo, historical, or live"
    ),
    reference_time: str | None = Query(
        default=None,
        description="Optional ISO-8601 UTC event reference timestamp"
    ),
):

    # =====================================================
    # 1. GET SPILL (READ-ONLY)
    # =====================================================

    spill_id = validate_spill_code(spill_id)
    spill = fetch_spill_by_code(supabase, spill_id)

    if not spill:

        raise HTTPException(
            status_code=404,
            detail=f"Spill '{spill_id}' not found"
        )

    spill_uuid = spill["id"]
    sat_row = fetch_satellite_image_by_id(supabase, spill.get("source_image_id"))

    # =====================================================
    # 2. GET DRIFT (PAGINATED)
    # =====================================================

    drift_points = fetch_all_paginated(
        lambda: (
            supabase
            .table("spill_drift_points")
            .select(
                "id, sequence_no, latitude, longitude, "
                "timestamp, path_type, "
                "model_source, confidence"
            )
            .eq("spill_id", spill_uuid)
            .order("sequence_no")
        )
    )

    historical_path = [
        point
        for point in drift_points
        if point["path_type"] == "historical"
        or point["path_type"] == "origin"
    ]

    predicted_path = [
        point
        for point in drift_points
        if point["path_type"] == "predicted"
    ]

    try:
        ctx = reconstruct_investigation_context_from_spill(
            spill,
            satellite_image_row=sat_row,
            mode_override=mode,
            reference_time_override=reference_time,
        )
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err))

    has_persisted_phase2_mode = spill.get("investigation_mode") in (
        InvestigationMode.DEMO.value,
        InvestigationMode.HISTORICAL.value,
        InvestigationMode.LIVE.value,
    )

    # =====================================================
    # 3. GET ATTRIBUTION
    # =====================================================

    try:

        if ctx.investigation_mode == InvestigationMode.DEMO and ctx.scenario_id and (mode is None or mode == InvestigationMode.DEMO.value):
            scenario = get_demo_scenario_by_id(ctx.scenario_id, reference_time=ctx.reference_time)
            if scenario is not None:
                attribution = calculate_attribution_for_spill(
                    spill_uuid,
                    spill_record=spill,
                    drift_points=drift_points or None,
                    vessel_positions=scenario["vessel_positions"],
                    vessel_names=scenario["vessel_names"],
                    vessel_details=scenario["vessel_details"],
                    save_to_db=False,
                    investigation_context=ctx,
                )
            else:
                attribution = []
        elif mode is not None or reference_time is not None or has_persisted_phase2_mode:
            attribution = calculate_attribution_for_spill(
                spill_uuid,
                spill_record=spill if has_persisted_phase2_mode else None,
                drift_points=drift_points if (has_persisted_phase2_mode and drift_points) else None,
                save_to_db=False,
                investigation_context=ctx,
            )
        else:
            attribution = calculate_attribution_for_spill(
                spill_uuid,
                save_to_db=False,
            )

    except Exception as e:

        attribution = []

        print(
            f"Attribution error for "
            f"{spill_id}: {e}"
        )

    # =====================================================
    # 4. GET ENVIRONMENTAL DATA (NO GLOBAL FALLBACK)
    # =====================================================

    nearest_env = None
    env_status = "degraded_no_environment"
    min_env_dist = None
    env_age_hours = None

    spill_time_dt = ctx.reference_time
    ref_source = ctx.reference_time_source

    environment = []
    if spill_time_dt is None:
        env_status = "degraded_unknown_reference_time"
    elif spill.get("centroid_latitude") is not None and spill.get("centroid_longitude") is not None:
        try:
            if ctx.investigation_mode == InvestigationMode.DEMO and ctx.scenario_id:
                scenario = get_demo_scenario_by_id(ctx.scenario_id, reference_time=spill_time_dt)
                environment = scenario["environment_records"] if scenario is not None else []
            else:
                environment = fetch_weather_window(
                    supabase,
                    reference_time=spill_time_dt,
                    window_hours=ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS,
                )

            disallow_synthetic = ctx.investigation_mode in (
                InvestigationMode.LIVE,
                InvestigationMode.HISTORICAL,
            )
            allow_future = ctx.investigation_mode != InvestigationMode.LIVE
            nearest_env, env_status, min_env_dist = get_nearest_environment(
                float(spill["centroid_latitude"]),
                float(spill["centroid_longitude"]),
                spill_time_dt,
                records=environment,
                return_status=True,
                disallow_synthetic=disallow_synthetic,
                allow_future_observations=allow_future,
            )
            if env_status == "normal" and not _has_usable_velocity_data(nearest_env):
                env_status = "degraded_invalid_environment"
                nearest_env = None
            if nearest_env is not None:
                env_time = parse_timestamp(nearest_env.get("timestamp"))
                if env_time is not None:
                    env_age_hours = abs((env_time - spill_time_dt).total_seconds()) / 3600.0
        except Exception as env_err:
            print(f"Error finding nearest environment for {spill_id}: {env_err}")
            nearest_env = None
            env_status = "degraded_invalid_environment"

    env_coverage_details = _build_coverage_details(
        status=env_status,
        min_distance_km=min_env_dist,
        max_distance_km=ENVIRONMENT_COVERAGE_THRESHOLD_KM,
        max_age_hours=ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS,
        age_hours=env_age_hours,
    )
    latest_env = nearest_env

    # =====================================================
    # 5. RETURN COMPLETE RESPONSE
    # =====================================================

    return {

        "spill": {

            "id":
                spill["id"],

            "spill_code":
                spill["spill_code"],

            "detected":
                spill["detected"],

            "confidence":
                spill["confidence"],

            "area_km2":
                spill["area_km2"],

            "centroid": {

                "latitude":
                    spill["centroid_latitude"],

                "longitude":
                    spill["centroid_longitude"]
            },

            "polygon":
                spill["polygon"],

            "detected_at":
                spill["detected_at"],

            "estimated_origin_at":
                spill["estimated_origin_at"],

            "estimated_age_hours":
                spill["estimated_age_hours"],

            "status":
                spill["status"],

            "source_image_id":
                spill["source_image_id"],

            "created_at":
                spill.get("created_at") or spill.get("processed_at") or spill.get("detected_at")
        },

        "drift": {

            "historical":
                historical_path,

            "predicted":
                predicted_path,

            "total_points":
                len(drift_points)
        },

        "attribution": {

            "candidates":
                attribution,

            "top_candidate":
                (
                    attribution[0]
                    if attribution
                    else None
                ),

            "total_candidates":
                len(attribution)
        },

        "environment": {

            "data":
                [nearest_env] if nearest_env is not None else [],

            "latest":
                latest_env,

            "status":
                env_status,

            "environmental_coverage":
                (env_status == "normal"),

            "coverage_details":
                env_coverage_details
        },

        "investigation_id":
            ctx.investigation_id,

        "investigation_mode":
            ctx.investigation_mode.value,

        "reference_time":
            spill_time_dt.isoformat() if spill_time_dt is not None else None,

        "reference_time_source":
            ref_source,

        "processed_at":
            ctx.processed_at.isoformat(),

        "acquired_at":
            ctx.acquisition_time.isoformat() if ctx.acquisition_time is not None else None,

        "acquisition_time_verified":
            ctx.acquisition_time_verified,

        "is_simulated":
            ctx.is_simulated,

        "data_provenance":
            {
                "sar": ctx.metadata_source,
                "ais": ctx.ais_data_source,
                "environment": (
                    nearest_env.get("source")
                    if nearest_env is not None and nearest_env.get("source")
                    else ctx.environment_data_source
                ),
                "scenario_id": ctx.scenario_id,
            },

        "warnings":
            ctx.warnings
    }