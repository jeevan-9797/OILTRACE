import logging
import time
from math import radians, sin, cos, sqrt, atan2
from datetime import datetime

from fastapi import APIRouter, HTTPException, Path, Query

from app.core.database import supabase
from app.core.attribution_weights import (
    ATTRIBUTION_WEIGHTS,
    ENVIRONMENT_COMPONENT_WEIGHTS,
)
from app.core.timeutil import parse_timestamp, is_valid_coordinate
from app.core.db_utils import (
    fetch_all_paginated,
    fetch_satellite_image_by_id,
    fetch_spill_by_code,
    fetch_spill_by_id,
    fetch_vessel_positions_window,
)
from app.core.investigation_context import (
    InvestigationContext,
    InvestigationMode,
    SYNTHETIC_AIS_SOURCES,
    reconstruct_investigation_context_from_spill,
)
from app.core.security import new_error_ref, validate_spill_code
from app.services.demo_scenario_service import get_demo_scenario_by_id
from app.schemas.attribution import (
    AttributionResponse,
    VesselScore
)


router = APIRouter(
    prefix="/api",
    tags=["Attribution"]
)

logger = logging.getLogger("oiltrace.attribution")

MODEL_VERSION = "v1.0.0"


# =========================================================
# TIME (imported from app.core.timeutil)
# =========================================================


# =========================================================
# HAVERSINE DISTANCE
# =========================================================

def haversine_km(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float
) -> float:

    R = 6371.0

    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)

    a = (
        sin(dlat / 2) ** 2
        +
        cos(radians(lat1))
        * cos(radians(lat2))
        * sin(dlon / 2) ** 2
    )

    c = 2 * atan2(
        sqrt(a),
        sqrt(1 - a)
    )

    return R * c


# =========================================================
# ATTRIBUTION ELIGIBILITY THRESHOLDS
# =========================================================

SPATIAL_THRESHOLD_KM = 50.0
TEMPORAL_THRESHOLD_HOURS = 24.0


# =========================================================
# SPATIAL SCORE
# =========================================================

def calculate_spatial_score(
    distance_km: float
) -> float:

    score = 100 - (
        distance_km / SPATIAL_THRESHOLD_KM * 100
    )

    return max(
        0,
        min(100, score)
    )


# =========================================================
# TEMPORAL SCORE
# =========================================================

def calculate_temporal_score(
    vessel_time: datetime,
    spill_time: datetime
) -> float:

    difference_hours = abs(
        (
            vessel_time - spill_time
        ).total_seconds()
    ) / 3600

    score = 100 - (
        difference_hours / TEMPORAL_THRESHOLD_HOURS * 100
    )

    return max(
        0,
        min(100, score)
    )


# =========================================================
# TRAJECTORY SCORE
# =========================================================

def calculate_trajectory_score(
    vessel_lat: float,
    vessel_lon: float,
    drift_points: list
) -> float:

    if not drift_points or not is_valid_coordinate(vessel_lat, vessel_lon):
        return 0

    minimum_distance = float("inf")

    for point in drift_points:

        if not is_valid_coordinate(point.get("latitude"), point.get("longitude")):
            continue

        distance = haversine_km(
            vessel_lat,
            vessel_lon,
            float(point["latitude"]),
            float(point["longitude"])
        )

        minimum_distance = min(
            minimum_distance,
            distance
        )

    if minimum_distance == float("inf"):
        return 0

    score = 100 - (
        minimum_distance / 50 * 100
    )

    return max(
        0,
        min(100, score)
    )


# =========================================================
# BEHAVIOUR SCORE
# =========================================================

def calculate_behaviour_score(
    position: dict
) -> float:

    speed = position.get(
        "speed_knots"
    )

    if speed is None:
        return 50

    speed = float(speed)

    if 2 <= speed <= 25:
        return 80

    if speed < 2:
        return 50

    return 60

def calculate_environment_score(
    vessel_position: dict,
    drift_points: list
) -> float:
    """
    Estimate how compatible a vessel's position/time is
    with the environmental drift trajectory.

    Higher score means the vessel is closer to the
    predicted environmental pathway.
    """

    if not drift_points:
        return 0.0

    if not is_valid_coordinate(
        vessel_position.get("latitude"),
        vessel_position.get("longitude"),
    ):
        return 0.0

    vessel_lat = float(
        vessel_position["latitude"]
    )

    vessel_lon = float(
        vessel_position["longitude"]
    )

    vessel_time = parse_timestamp(
        vessel_position.get("timestamp")
    )
    if vessel_time is None:
        return 0.0

    best_score = 0.0

    for point in drift_points:

        if not is_valid_coordinate(point.get("latitude"), point.get("longitude")):
            continue

        point_lat = float(
            point["latitude"]
        )

        point_lon = float(
            point["longitude"]
        )

        point_time = parse_timestamp(
            point.get("timestamp")
        )
        if point_time is None:
            continue

        distance_km = haversine_km(
            vessel_lat,
            vessel_lon,
            point_lat,
            point_lon
        )

        time_difference_hours = abs(
            (
                vessel_time - point_time
            ).total_seconds()
        ) / 3600.0

        # Spatial compatibility:
        # 50 km or more = 0
        spatial_component = max(
            0.0,
            min(
                100.0,
                100.0
                - (
                    distance_km
                    / 50.0
                    * 100.0
                )
            )
        )

        # Temporal compatibility:
        # 24 hours or more = 0
        temporal_component = max(
            0.0,
            min(
                100.0,
                100.0
                - (
                    time_difference_hours
                    / 24.0
                    * 100.0
                )
            )
        )

        score = (
            spatial_component * ENVIRONMENT_COMPONENT_WEIGHTS["spatial"]
            + temporal_component * ENVIRONMENT_COMPONENT_WEIGHTS["temporal"]
        )

        best_score = max(
            best_score,
            score
        )

    return best_score
# =========================================================
# REUSABLE ATTRIBUTION CALCULATION
# =========================================================

def calculate_attribution_for_spill(
    spill_uuid: str,
    spill_record: dict | None = None,
    drift_points: list | None = None,
    vessel_positions: dict | None = None,
    vessel_names: dict | None = None,
    save_to_db: bool = True,
    return_db_rows: bool = False,
    vessel_details: dict | None = None,
    investigation_context: InvestigationContext | None = None,
    reference_time: datetime | None = None,
):
    """
    Calculate, rank and save vessel attribution
    for a spill UUID.

    Returns:
        List of ranked vessel candidates.
    """

    # =====================================================
    # 1. GET SPILL
    # =====================================================

    if spill_record:
        # In-memory data reuse: use provided spill record to eliminate redundant Supabase SELECT
        spill = spill_record
    else:
        spill = fetch_spill_by_id(supabase, spill_uuid)
        if not spill:
            raise ValueError(
                f"Spill '{spill_uuid}' not found"
            )

    spill_code = spill["spill_code"]

    spill_lat = float(
        spill["centroid_latitude"]
    )

    spill_lon = float(
        spill["centroid_longitude"]
    )

    # =====================================================
    # 2. SPILL / INVESTIGATION REFERENCE TIME
    # =====================================================

    if investigation_context is not None:
        if investigation_context.reference_time is None:
            logger.info(
                "[ATTRIBUTION] Skipping attribution for spill %s (%s): reference_time is unknown",
                spill_code,
                investigation_context.investigation_mode.value,
            )
            return ([], []) if return_db_rows else []
        spill_time = parse_timestamp(investigation_context.reference_time)
    elif reference_time is not None:
        spill_time = parse_timestamp(reference_time)
    else:
        spill_time_string = (
            spill.get("estimated_origin_at")
            or spill.get("detected_at")
        )

        if not spill_time_string:

            raise ValueError(
                "Spill has no usable timestamp"
            )

        spill_time = parse_timestamp(
            spill_time_string
        )

    if spill_time is None:

        raise ValueError(
            "Spill has no usable timestamp"
        )

    # =====================================================
    # 3. DRIFT POINTS
    # =====================================================

    if drift_points is not None:
        # In-memory data reuse: use generated drift points directly to eliminate redundant Supabase SELECT
        pass
    else:
        drift_points = fetch_all_paginated(
            lambda: (
                supabase
                .table("spill_drift_points")
                .select(
                    "id, latitude, longitude, "
                    "timestamp, path_type, sequence_no"
                )
                .eq("spill_id", spill_uuid)
                .order("sequence_no")
            )
        )

    # =====================================================
    # 4. VESSEL POSITIONS & NAMES
    # =====================================================

    ais_started = time.perf_counter()

    if vessel_positions is not None and vessel_names is not None:
        # Per-request shared data reuse: use pre-fetched vessel positions and names
        logger.info(
            "[TIMING] ais: %.2fs",
            time.perf_counter() - ais_started
        )
    else:
        positions = fetch_vessel_positions_window(
            supabase,
            reference_time=spill_time,
            window_hours=TEMPORAL_THRESHOLD_HOURS,
        )

        if not positions:
            logger.info(
                "[TIMING] ais: %.2fs",
                time.perf_counter() - ais_started
            )
            logger.info(
                "[TIMING] attribution: %.2fs",
                0.0
            )

            return []

        # =====================================================
        # 5. GROUP POSITIONS BY MMSI
        # =====================================================

        vessel_positions = {}

        for position in positions:

            mmsi = str(
                position["mmsi"]
            )

            if mmsi not in vessel_positions:

                vessel_positions[mmsi] = []

            vessel_positions[mmsi].append(
                position
            )

        # =====================================================
        # 6. VESSEL NAMES
        # =====================================================

        mmsis = list(
            vessel_positions.keys()
        )

        vessels_response = (
            supabase
            .table("vessels")
            .select(
                "mmsi, name, vessel_type, flag"
            )
            .in_(
                "mmsi",
                mmsis
            )
            .execute()
        )

        vessel_names = {}
        if vessel_details is None:
            vessel_details = {}

        for vessel in (
            vessels_response.data
            or []
        ):
            v_mmsi = str(vessel["mmsi"])
            vessel_names[v_mmsi] = (
                vessel.get("name")
                or "UNKNOWN VESSEL"
            )
            vessel_details[v_mmsi] = vessel

        logger.info(
            "[TIMING] ais: %.2fs",
            time.perf_counter() - ais_started
        )

    # =====================================================
    # 7. CALCULATE SCORES
    # =====================================================

    attribution_started = time.perf_counter()
    candidates = []

    best_positions = {}

    for mmsi, positions_for_vessel in (
        vessel_positions.items()
    ):

        best_eligible_position = None
        best_eligible_score = -1
        best_overall_position = None
        best_overall_score = -1

        disallow_synthetic_ais = (
            investigation_context is not None
            and investigation_context.investigation_mode in (
                InvestigationMode.LIVE,
                InvestigationMode.HISTORICAL,
            )
        )

        for position in positions_for_vessel:

            if disallow_synthetic_ais:
                pos_source = str(position.get("source") or "").strip().lower()
                if pos_source in SYNTHETIC_AIS_SOURCES:
                    continue

            if not is_valid_coordinate(
                position.get("latitude"),
                position.get("longitude"),
            ):
                logger.warning(
                    "[ATTRIBUTION] Skipping AIS position for MMSI %s with invalid coordinates",
                    mmsi,
                )
                continue

            vessel_time = parse_timestamp(
                position.get("timestamp")
            )
            if vessel_time is None:
                logger.warning(
                    "[ATTRIBUTION] Skipping AIS position for MMSI %s with invalid timestamp: %r",
                    mmsi,
                    position.get("timestamp"),
                )
                continue

            latitude = float(
                position["latitude"]
            )

            longitude = float(
                position["longitude"]
            )

            # -------------------------------------------------
            # Spatial
            # -------------------------------------------------

            distance_km = haversine_km(
                spill_lat,
                spill_lon,
                latitude,
                longitude
            )

            spatial_score = (
                calculate_spatial_score(
                    distance_km
                )
            )

            # -------------------------------------------------
            # Temporal
            # -------------------------------------------------

            temporal_score = (
                calculate_temporal_score(
                    vessel_time,
                    spill_time
                )
            )

            difference_hours = abs(
                (vessel_time - spill_time).total_seconds()
            ) / 3600.0

            # -------------------------------------------------
            # Trajectory
            # -------------------------------------------------

            trajectory_score = (
                calculate_trajectory_score(
                    latitude,
                    longitude,
                    drift_points
                )
            )

            valid_drift_points = [
                point for point in (drift_points or [])
                if is_valid_coordinate(point.get("latitude"), point.get("longitude"))
            ]
            min_drift_distance = None
            if valid_drift_points:
                min_drift_distance = min(
                    haversine_km(
                        latitude,
                        longitude,
                        float(point["latitude"]),
                        float(point["longitude"])
                    )
                    for point in valid_drift_points
                )

            # -------------------------------------------------
            # Behaviour
            # -------------------------------------------------

            behaviour_score = (
                calculate_behaviour_score(
                    position
                )
            )

            # -------------------------------------------------
            # Environment
            # -------------------------------------------------

            environment_score = calculate_environment_score(
                position,
                drift_points
            )

            # -------------------------------------------------
            # Final score (EXACT EXISTING FORMULA & WEIGHTS)
            # -------------------------------------------------

            final_score = sum(
                score * ATTRIBUTION_WEIGHTS[name]
                for name, score in {
                    "spatial": spatial_score,
                    "trajectory": trajectory_score,
                    "temporal": temporal_score,
                    "environment": environment_score,
                    "behaviour": behaviour_score,
                }.items()
            )

            # -------------------------------------------------
            # Eligibility classification
            # -------------------------------------------------

            is_spatial_eligible = distance_km <= SPATIAL_THRESHOLD_KM
            is_temporal_eligible = difference_hours <= TEMPORAL_THRESHOLD_HOURS

            if is_spatial_eligible and is_temporal_eligible:
                eligibility_status = "eligible"
            elif not is_spatial_eligible and not is_temporal_eligible:
                eligibility_status = "out_of_range_and_time"
            elif not is_spatial_eligible:
                eligibility_status = "out_of_range"
            else:
                eligibility_status = "out_of_time_window"

            evaluated_position = {
                "position": position,
                "distance_km": distance_km,
                "spatial": spatial_score,
                "temporal": temporal_score,
                "trajectory": trajectory_score,
                "environment": environment_score,
                "behaviour": behaviour_score,
                "final": final_score,
                "temporal_difference_hours": round(difference_hours, 2),
                "trajectory_min_distance_km": (
                    round(min_drift_distance, 3)
                    if min_drift_distance is not None
                    else None
                ),
                "eligibility_status": eligibility_status
            }

            if eligibility_status == "eligible":
                if final_score > best_eligible_score:
                    best_eligible_score = final_score
                    best_eligible_position = evaluated_position

            if final_score > best_overall_score:
                best_overall_score = final_score
                best_overall_position = evaluated_position

        # =====================================================
        # Eligibility Gate: Only eligible candidates are kept
        # =====================================================

        if best_eligible_position is not None:

            best_positions[mmsi] = (
                best_eligible_position
            )

            candidates.append(
                {
                    "mmsi": mmsi,

                    "vessel_name":
                        vessel_names.get(
                            mmsi,
                            "UNKNOWN VESSEL"
                        ),

                    "spatial_score":
                        round(
                            best_eligible_position["spatial"],
                            1
                        ),

                    "temporal_score":
                        round(
                            best_eligible_position["temporal"],
                            1
                        ),

                    "trajectory_score":
                        round(
                            best_eligible_position["trajectory"],
                            1
                        ),

                    "behaviour_score":
                        round(
                            best_eligible_position["behaviour"],
                            1
                        ),
                    "environment_score":
                        round( 
                            best_eligible_position["environment"],
                            1
                        ),
                    "final_score":
                        round(
                            best_eligible_position["final"],
                            1
                        )
                }
            )
        else:
            exclusion_reason = (
                best_overall_position["eligibility_status"]
                if best_overall_position
                else "out_of_range_and_time"
            )
            logger.info(
                "[ATTRIBUTION] Vessel MMSI %s excluded by eligibility gate: %s "
                "(best_distance=%.1f km, best_time_delta=%.1f h)",
                mmsi,
                exclusion_reason,
                best_overall_position["distance_km"] if best_overall_position else -1.0,
                best_overall_position["temporal_difference_hours"] if best_overall_position else -1.0
            )

    # =====================================================
    # 8. RANK
    # =====================================================

    candidates.sort(
        key=lambda x: x["final_score"],
        reverse=True
    )

    # =====================================================
    # 9. PREPARE DATABASE ROWS
    # =====================================================

    database_rows = []

    for rank, candidate in enumerate(
        candidates,
        start=1
    ):

        mmsi = candidate["mmsi"]

        best = best_positions[mmsi]

        position = best["position"]

        evidence = {

            "distance_km":
                round(
                    best["distance_km"],
                    3
                ),

            "vessel_position": {

                "latitude":
                    float(
                        position["latitude"]
                    ),

                "longitude":
                    float(
                        position["longitude"]
                    ),

                "timestamp":
                    position["timestamp"],

                "speed_knots":
                    (
                        float(
                            position["speed_knots"]
                        )
                        if position.get(
                            "speed_knots"
                        ) is not None
                        else None
                    ),

                "heading_deg":
                    (
                        float(
                            position["heading_deg"]
                        )
                        if position.get(
                            "heading_deg"
                        ) is not None
                        else None
                    )
            },

            "spill_position": {

                "latitude":
                    spill_lat,

                "longitude":
                    spill_lon
            },

            "weights": ATTRIBUTION_WEIGHTS,

            "drift_points_used":
                len(drift_points),

            "eligibility_status":
                best.get("eligibility_status", "eligible"),

            "reference_time":
                spill_time.isoformat(),
        }

        if investigation_context is not None:
            evidence["investigation_mode"] = investigation_context.investigation_mode.value
            evidence["reference_time_source"] = investigation_context.reference_time_source
            evidence["ais_data_source"] = (
                position.get("source") or investigation_context.ais_data_source
            )
            evidence["is_simulated"] = investigation_context.is_simulated

        if best.get("temporal_difference_hours") is not None:
            evidence["temporal_difference_hours"] = best["temporal_difference_hours"]

        if best.get("trajectory_min_distance_km") is not None:
            evidence["trajectory_min_distance_km"] = best["trajectory_min_distance_km"]

        # Attach explainability fields to candidate object
        candidate["rank"] = rank
        candidate["evidence"] = evidence

        v_info = vessel_details.get(str(mmsi), {}) if vessel_details else {}
        candidate["vessel_type"] = v_info.get("vessel_type")
        candidate["flag"] = v_info.get("flag")

        database_rows.append(
            {

                "spill_id":
                    spill_uuid,

                "mmsi":
                    int(mmsi),

                "spatial_score":
                    round(
                        best["spatial"],
                        2
                    ),

                "temporal_score":
                    round(
                        best["temporal"],
                        2
                    ),

                "trajectory_score":
                    round(
                        best["trajectory"],
                        2
                    ),

                "behaviour_score":
                    round(
                        best["behaviour"],
                        2
                    ),

                "environment_score":
                    round(
        best["environment"],
        2
                     ),

                "final_score":
                    round(
                        best["final"],
                        2
                    ),

                "rank":
                    rank,

                "evidence":
                    evidence,

                "model_version":
                    MODEL_VERSION
            }
        )

    # =====================================================
    # 10. SAVE TO DATABASE
    # =====================================================

    if database_rows and save_to_db:

        (
            supabase
            .table("attribution_scores")
            .upsert(
                database_rows,
                on_conflict="spill_id,mmsi"
            )
            .execute()
        )

    logger.info(
        "[TIMING] attribution: %.2fs",
        time.perf_counter() - attribution_started
    )

    # =====================================================
    # 11. RETURN CANDIDATES
    # =====================================================

    if return_db_rows:
        return candidates, database_rows

    return candidates


# =========================================================
# API ENDPOINT
# =========================================================

@router.get(
    "/spills/{spill_id}/attribution",
    response_model=AttributionResponse,
    summary="Get attribution scores for a specific spill"
)
def get_attribution(
    spill_id: str = Path(
        ...,
        description="The unique spill code",
        example="SP-001"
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
    # Find spill UUID
    # =====================================================

    spill_id = validate_spill_code(spill_id)
    spill_row = fetch_spill_by_code(supabase, spill_id)

    if not spill_row:

        raise HTTPException(
            status_code=404,
            detail=f"Spill '{spill_id}' not found"
        )

    spill_uuid = spill_row["id"]
    sat_row = fetch_satellite_image_by_id(supabase, spill_row.get("source_image_id"))

    try:
        ctx = reconstruct_investigation_context_from_spill(
            spill_row,
            satellite_image_row=sat_row,
            mode_override=mode,
            reference_time_override=reference_time,
        )
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err))

    has_persisted_phase2_mode = spill_row.get("investigation_mode") in (
        InvestigationMode.DEMO.value,
        InvestigationMode.HISTORICAL.value,
        InvestigationMode.LIVE.value,
    )

    # =====================================================
    # Calculate attribution
    # =====================================================

    try:

        if ctx.investigation_mode == InvestigationMode.DEMO and ctx.scenario_id and (mode is None or mode == InvestigationMode.DEMO.value):
            scenario = get_demo_scenario_by_id(ctx.scenario_id, reference_time=ctx.reference_time)
            if scenario is not None:
                candidates = calculate_attribution_for_spill(
                    spill_uuid,
                    spill_record=spill_row,
                    vessel_positions=scenario["vessel_positions"],
                    vessel_names=scenario["vessel_names"],
                    vessel_details=scenario["vessel_details"],
                    save_to_db=False,
                    investigation_context=ctx,
                )
            else:
                candidates = []
        elif mode is not None or reference_time is not None or has_persisted_phase2_mode:
            candidates = calculate_attribution_for_spill(
                spill_uuid,
                spill_record=spill_row if has_persisted_phase2_mode else None,
                save_to_db=False,
                investigation_context=ctx,
            )
        else:
            candidates = calculate_attribution_for_spill(
                spill_uuid,
                save_to_db=False,
            )

    except Exception as e:
        err_ref = new_error_ref()
        logger.exception("Attribution calculation failed [%s] for spill=%s: %s", err_ref, spill_id, e)
        raise HTTPException(
            status_code=500,
            detail=f"Attribution calculation failed (ref: {err_ref})"
        )

    # =====================================================
    # Convert to response schema
    # =====================================================

    response_candidates = [

        VesselScore(
            mmsi=candidate["mmsi"],

            vessel_name=
                candidate["vessel_name"],

            spatial_score=
                candidate["spatial_score"],

            temporal_score=
                candidate["temporal_score"],

            trajectory_score=
                candidate["trajectory_score"],

            behaviour_score=
                candidate["behaviour_score"],
            environment_score=
                candidate["environment_score"],
            final_score=
                candidate["final_score"],
            rank=
                candidate.get("rank"),
            evidence=
                candidate.get("evidence"),
            vessel_type=
                candidate.get("vessel_type"),
            flag=
                candidate.get("flag")
        )

        for candidate in candidates
    ]

    ref_iso = (
        ctx.reference_time.isoformat()
        if ctx.reference_time is not None
        else (spill_row.get("estimated_origin_at") or spill_row.get("detected_at"))
    )
    ref_source = ctx.reference_time_source
    if response_candidates:
        ais_status = (
            "synthetic_demo_calculated"
            if ctx.investigation_mode == InvestigationMode.DEMO
            else "calculated"
        )
    elif ctx.reference_time is None:
        ais_status = "skipped_unknown_reference_time"
    elif ctx.investigation_mode == InvestigationMode.LIVE and ctx.ais_data_source == "unavailable":
        ais_status = "live_ais_unavailable"
    else:
        ais_status = "no_eligible_vessels"

    return AttributionResponse(
        spill_id=spill_id,
        candidates=response_candidates,
        investigation_mode=ctx.investigation_mode.value,
        reference_time=ref_iso,
        reference_time_source=ref_source,
        ais_status=ais_status,
        data_provenance={
            "sar": ctx.metadata_source,
            "ais": ctx.ais_data_source,
            "environment": ctx.environment_data_source,
        },
        warnings=ctx.warnings,
    )
