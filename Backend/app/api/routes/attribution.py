import logging
import time
from math import radians, sin, cos, sqrt, atan2
from datetime import datetime

from fastapi import APIRouter, HTTPException, Path

from app.core.database import supabase
from app.core.attribution_weights import ATTRIBUTION_WEIGHTS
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
# TIME
# =========================================================

def parse_timestamp(value):

    if isinstance(value, datetime):
        return value

    if not value:
        return None

    return datetime.fromisoformat(
        str(value).replace("Z", "+00:00")
    )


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

    if not drift_points:
        return 0

    minimum_distance = float("inf")

    for point in drift_points:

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

    vessel_lat = float(
        vessel_position["latitude"]
    )

    vessel_lon = float(
        vessel_position["longitude"]
    )

    vessel_time = parse_timestamp(
        vessel_position["timestamp"]
    )

    best_score = 0.0

    for point in drift_points:

        point_lat = float(
            point["latitude"]
        )

        point_lon = float(
            point["longitude"]
        )

        point_time = parse_timestamp(
            point["timestamp"]
        )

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
            spatial_component * ATTRIBUTION_WEIGHTS["spatial"]
            + temporal_component * ATTRIBUTION_WEIGHTS["temporal"]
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
    vessel_details: dict | None = None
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
        spill_response = (
            supabase
            .table("spills")
            .select(
                "id, spill_code, "
                "centroid_latitude, "
                "centroid_longitude, "
                "detected_at, "
                "estimated_origin_at"
            )
            .eq("id", spill_uuid)
            .limit(1)
            .execute()
        )

        if not spill_response.data:

            raise ValueError(
                f"Spill '{spill_uuid}' not found"
            )

        spill = spill_response.data[0]

    spill_code = spill["spill_code"]

    spill_lat = float(
        spill["centroid_latitude"]
    )

    spill_lon = float(
        spill["centroid_longitude"]
    )

    # =====================================================
    # 2. SPILL TIME
    # =====================================================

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

    # =====================================================
    # 3. DRIFT POINTS
    # =====================================================

    if drift_points is not None:
        # In-memory data reuse: use generated drift points directly to eliminate redundant Supabase SELECT
        pass
    else:
        drift_response = (
            supabase
            .table("spill_drift_points")
            .select(
                "latitude, longitude, "
                "timestamp, path_type"
            )
            .eq(
                "spill_id",
                spill_uuid
            )
            .order(
                "sequence_no"
            )
            .execute()
        )

        drift_points = (
            drift_response.data
            or []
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
        positions_response = (
            supabase
            .table("vessel_positions")
            .select(
                "mmsi, timestamp, latitude, "
                "longitude, speed_knots, "
                "heading_deg"
            )
            .execute()
        )

        positions = (
            positions_response.data
            or []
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

        for position in positions_for_vessel:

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

            vessel_time = parse_timestamp(
                position["timestamp"]
            )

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

            min_drift_distance = None
            if drift_points:
                min_drift_distance = min(
                    haversine_km(
                        latitude,
                        longitude,
                        float(point["latitude"]),
                        float(point["longitude"])
                    )
                    for point in drift_points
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
                best.get("eligibility_status", "eligible")
        }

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
    )
):

    # =====================================================
    # Find spill UUID
    # =====================================================

    spill_response = (
        supabase
        .table("spills")
        .select("id, spill_code")
        .eq(
            "spill_code",
            spill_id
        )
        .limit(1)
        .execute()
    )

    if not spill_response.data:

        raise HTTPException(
            status_code=404,
            detail=f"Spill '{spill_id}' not found"
        )

    spill_uuid = (
        spill_response.data[0]["id"]
    )

    # =====================================================
    # Calculate attribution
    # =====================================================

    try:

        candidates = (
            calculate_attribution_for_spill(
                spill_uuid
            )
        )

    except Exception as e:

        raise HTTPException(
            status_code=500,
            detail=str(e)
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

    return AttributionResponse(
        spill_id=spill_id,
        candidates=response_candidates
    )
