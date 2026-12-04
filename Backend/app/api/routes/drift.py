import os
from datetime import datetime, timedelta, timezone
from math import radians, sin, cos, sqrt, atan2, asin, isfinite

from fastapi import APIRouter, HTTPException, Path, Query
from pydantic import BaseModel, Field

from app.core.database import supabase
from app.core.timeutil import parse_timestamp, is_valid_coordinate
from app.core.db_utils import (
    fetch_all_paginated,
    fetch_satellite_image_by_id,
    fetch_spill_by_code,
    fetch_spill_by_id,
    fetch_weather_window,
)
from app.core.investigation_context import (
    InvestigationContext,
    InvestigationMode,
    SYNTHETIC_ENV_SOURCES,
    reconstruct_investigation_context_from_spill,
)
from app.core.security import validate_spill_code
from app.services.demo_scenario_service import get_demo_scenario_by_id


router = APIRouter(
    prefix="/api",
    tags=["Drift"]
)


# =========================================================
# CONFIGURATION
# =========================================================

EARTH_RADIUS_KM = 6371.0

# 1 knot = 1.852 km/h
KNOT_TO_KMH = 1.852

# Small contribution from wind to surface drift
WIND_DRIFT_FACTOR = 0.03

# Number of FUTURE prediction points
PREDICTION_POINTS = 5

# Time between predictions
STEP_HOURS = 3

MODEL_SOURCE = "environmental-drift-v1"
MODEL_SOURCE_DEGRADED = "environmental-drift-v1-degraded"

# Maximum distance (km) to accept weather/ocean observation for drift modeling
ENVIRONMENT_COVERAGE_THRESHOLD_KM = 100.0

# Maximum age (hours) to accept weather/ocean observation relative to spill/drift time.
# Defaults to 24.0 hours to align with synoptic marine forecast/buoy validity and the 24h attribution gate.
ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS = float(
    os.getenv("OILTRACE_ENV_FRESHNESS_HOURS", "24.0")
)


# =========================================================
# API SCHEMAS
# =========================================================

class Coordinates(BaseModel):
    latitude: float
    longitude: float


class TrajectoryPoint(Coordinates):
    timestamp: datetime


class DriftResponse(BaseModel):
    spill_id: str
    origin: Coordinates
    historical_path: list[TrajectoryPoint]
    predicted_path: list[TrajectoryPoint]
    status: str = "normal"
    environmental_coverage: bool = True
    coverage_details: dict | None = None
    investigation_mode: str | None = None
    reference_time: str | None = None
    reference_time_source: str | None = None
    data_provenance: dict | None = None
    warnings: list[str] = Field(default_factory=list)


# =========================================================
# MOVE GEOGRAPHIC POINT
# =========================================================

def move_point(
    latitude: float,
    longitude: float,
    distance_km: float,
    bearing_deg: float
):
    """
    Move a geographic point by distance_km
    along bearing_deg.

    Bearing:
        0   = North
        90  = East
        180 = South
        270 = West

    Returns:
        (latitude, longitude)
    """

    lat1 = radians(latitude)
    lon1 = radians(longitude)
    bearing = radians(bearing_deg)

    angular_distance = (
        distance_km / EARTH_RADIUS_KM
    )

    # -----------------------------------------------------
    # New latitude
    # -----------------------------------------------------

    lat2_value = (
        sin(lat1) * cos(angular_distance)
        +
        cos(lat1)
        * sin(angular_distance)
        * cos(bearing)
    )

    # Protect against floating-point errors
    lat2_value = max(
        -1.0,
        min(1.0, lat2_value)
    )

    lat2 = asin(lat2_value)

    # -----------------------------------------------------
    # New longitude
    # -----------------------------------------------------

    lon2 = lon1 + atan2(
        sin(bearing)
        * sin(angular_distance)
        * cos(lat1),

        cos(angular_distance)
        -
        sin(lat1) * sin(lat2)
    )

    # Normalize longitude to -180 ... +180
    lon2 = (
        lon2 + 3.141592653589793
    ) % (
        2 * 3.141592653589793
    ) - 3.141592653589793

    return (
        lat2 * 180.0 / 3.141592653589793,
        lon2 * 180.0 / 3.141592653589793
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
    """Calculate the great circle distance between two points on Earth in km."""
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

    return EARTH_RADIUS_KM * c


# =========================================================
# FIND NEAREST ENVIRONMENTAL DATA
# =========================================================

def _parse_optional_finite_float(value):
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if isfinite(parsed) else None


def _is_valid_environment_record(record: dict) -> bool:
    if not isinstance(record, dict):
        return False
    if not is_valid_coordinate(record.get("latitude"), record.get("longitude")):
        return False
    if parse_timestamp(record.get("timestamp")) is None:
        return False

    for speed_field in ("wind_speed", "current_speed"):
        if record.get(speed_field) is not None:
            parsed = _parse_optional_finite_float(record.get(speed_field))
            if parsed is None or parsed < 0.0:
                return False

    for dir_field in ("wind_direction", "current_direction"):
        if record.get(dir_field) is not None:
            if _parse_optional_finite_float(record.get(dir_field)) is None:
                return False

    return True


def _has_usable_velocity_data(record: dict | None) -> bool:
    if not record or not _is_valid_environment_record(record):
        return False
    wind_speed = _parse_optional_finite_float(record.get("wind_speed"))
    current_speed = _parse_optional_finite_float(record.get("current_speed"))
    return wind_speed is not None or current_speed is not None


def _build_coverage_details(
    status: str,
    min_distance_km: float | None,
    max_distance_km: float,
    max_age_hours: float | None,
    age_hours: float | None = None,
) -> dict:
    if status == "normal":
        reason = "Environmental data available within coverage and freshness thresholds"
    elif status == "degraded_outside_environment_coverage":
        reason = (
            f"Nearest weather/ocean station is {round(min_distance_km, 1)} km away, "
            f"exceeding the {max_distance_km} km threshold"
        )
    elif status == "degraded_stale_environment":
        reason = (
            f"Nearest weather/ocean observation within {max_distance_km} km exceeds "
            f"the {max_age_hours} h freshness threshold"
        )
    elif status == "degraded_invalid_environment":
        reason = "Available weather/ocean records are invalid or missing velocity measurements"
    elif status == "degraded_unknown_reference_time":
        reason = "Spill or satellite acquisition reference time is unknown; drift advection skipped"
    elif status == "degraded_future_environment":
        reason = "Available environmental observations are dated after the operational reference time"
    else:
        reason = "No weather/ocean observations available in database"

    return {
        "status": status,
        "threshold_km": max_distance_km,
        "max_age_hours": max_age_hours,
        "nearest_station_distance_km": (
            round(min_distance_km, 1) if min_distance_km is not None else None
        ),
        "nearest_observation_age_hours": (
            round(age_hours, 2) if age_hours is not None else None
        ),
        "reason": reason,
    }


def _select_nearest_environment(
    records: list,
    latitude: float,
    longitude: float,
    timestamp: datetime,
    max_distance_km: float = ENVIRONMENT_COVERAGE_THRESHOLD_KM,
    max_age_hours: float | None = ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS,
    disallow_synthetic: bool = False,
    allow_future_observations: bool = True,
):
    """
    Select the closest valid observation from an already-loaded snapshot within
    max_distance_km and max_age_hours.

    Returns:
        (best_record, status, min_distance_km)
    """

    if not records:
        return None, "degraded_no_environment", None

    ref_time = parse_timestamp(timestamp)
    if ref_time is None:
        return None, "degraded_unknown_reference_time", None

    best_record = None
    best_score = float("inf")
    min_distance_km = float("inf")
    valid_count = 0
    non_synthetic_count = 0
    saw_future_in_range = False

    for record in records:
        if not _is_valid_environment_record(record):
            continue

        valid_count += 1
        if disallow_synthetic:
            rec_source = str(record.get("source") or "").strip().lower()
            if rec_source in SYNTHETIC_ENV_SOURCES:
                continue
        non_synthetic_count += 1

        record_lat = float(record["latitude"])
        record_lon = float(record["longitude"])
        dist_km = haversine_km(latitude, longitude, record_lat, record_lon)
        if dist_km < min_distance_km:
            min_distance_km = dist_km

        if dist_km > max_distance_km:
            continue

        record_time = parse_timestamp(record["timestamp"])
        if not allow_future_observations and record_time > ref_time:
            saw_future_in_range = True
            continue

        temporal_difference = abs(
            (record_time - ref_time).total_seconds()
        ) / 3600.0

        if max_age_hours is not None and temporal_difference > max_age_hours:
            continue

        spatial_score = (
            (record_lat - latitude) ** 2
            + (record_lon - longitude) ** 2
        )
        score = spatial_score + temporal_difference / 100.0

        if score < best_score:
            best_score = score
            best_record = record

    if valid_count == 0:
        return None, "degraded_invalid_environment", None

    if non_synthetic_count == 0:
        return None, "degraded_no_environment", None

    if min_distance_km > max_distance_km:
        return None, "degraded_outside_environment_coverage", min_distance_km

    if best_record is None:
        if saw_future_in_range:
            return None, "degraded_future_environment", min_distance_km
        return None, "degraded_stale_environment", min_distance_km

    return best_record, "normal", min_distance_km


def get_nearest_environment(
    latitude: float,
    longitude: float,
    timestamp: datetime,
    records: list | None = None,
    max_distance_km: float = ENVIRONMENT_COVERAGE_THRESHOLD_KM,
    max_age_hours: float | None = ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS,
    return_status: bool = False,
    disallow_synthetic: bool = False,
    allow_future_observations: bool = True,
):
    """
    Find the closest weather/ocean observation based on location and time.
    If return_status is True, returns (best_record, status, min_distance_km).
    If return_status is False, returns best_record (or None if degraded/unavailable).
    """

    if records is None:
        window_h = max_age_hours if max_age_hours is not None else ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS
        records = fetch_weather_window(
            supabase,
            reference_time=timestamp if max_age_hours is not None else None,
            window_hours=window_h,
        )

    best_record, status, min_distance_km = _select_nearest_environment(
        records,
        latitude,
        longitude,
        timestamp,
        max_distance_km=max_distance_km,
        max_age_hours=max_age_hours,
        disallow_synthetic=disallow_synthetic,
        allow_future_observations=allow_future_observations,
    )

    if return_status:
        return best_record, status, min_distance_km

    return best_record


# =========================================================
# CALCULATE ONE DRIFT STEP
# =========================================================

def calculate_drift_step(
    latitude: float,
    longitude: float,
    timestamp: datetime,
    hours: float,
    environment_records: list | None = None,
    max_age_hours: float | None = ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS,
    disallow_synthetic: bool = False,
    allow_future_observations: bool = True,
):
    """
    Calculate one environmental drift step.

    Ocean current:
        Main movement

    Wind:
        Small secondary surface-drift contribution
    """

    environment = get_nearest_environment(
        latitude,
        longitude,
        timestamp,
        records=environment_records,
        max_age_hours=max_age_hours,
        disallow_synthetic=disallow_synthetic,
        allow_future_observations=allow_future_observations,
    )

    # -----------------------------------------------------
    # No reliable environmental data (do not treat unknown as calm water)
    # -----------------------------------------------------

    if not environment or not _has_usable_velocity_data(environment):

        return (
            latitude,
            longitude,
            None,
            0.30
        )

    # -----------------------------------------------------
    # Current
    # -----------------------------------------------------

    current_speed = float(
        environment.get("current_speed") or 0
    )

    current_direction = float(
        environment.get("current_direction") or 0
    )

    # -----------------------------------------------------
    # Wind
    # -----------------------------------------------------

    wind_speed = float(
        environment.get("wind_speed") or 0
    )

    wind_direction = float(
        environment.get("wind_direction") or 0
    )

    # -----------------------------------------------------
    # Current displacement
    #
    # Current speed is treated as knots.
    # -----------------------------------------------------

    current_distance_km = (
        current_speed
        * KNOT_TO_KMH
        * hours
    )

    # -----------------------------------------------------
    # Wind displacement
    # -----------------------------------------------------

    wind_drift_speed = (
        wind_speed
        * WIND_DRIFT_FACTOR
    )

    wind_distance_km = (
        wind_drift_speed
        * KNOT_TO_KMH
        * hours
    )

    # -----------------------------------------------------
    # Current vector
    # -----------------------------------------------------

    current_angle = radians(
        current_direction
    )

    current_x = (
        current_distance_km
        * sin(current_angle)
    )

    current_y = (
        current_distance_km
        * cos(current_angle)
    )

    # -----------------------------------------------------
    # Wind vector
    # -----------------------------------------------------

    wind_angle = radians(
        wind_direction
    )

    wind_x = (
        wind_distance_km
        * sin(wind_angle)
    )

    wind_y = (
        wind_distance_km
        * cos(wind_angle)
    )

    # -----------------------------------------------------
    # Combine current + wind
    # -----------------------------------------------------

    total_x = (
        current_x + wind_x
    )

    total_y = (
        current_y + wind_y
    )

    total_distance_km = sqrt(
        total_x ** 2
        + total_y ** 2
    )

    # -----------------------------------------------------
    # No movement
    # -----------------------------------------------------

    if total_distance_km <= 0:

        return (
            latitude,
            longitude,
            environment,
            0.30
        )

    # -----------------------------------------------------
    # Resulting bearing
    # -----------------------------------------------------

    bearing = atan2(
        total_x,
        total_y
    ) * 180.0 / 3.141592653589793

    bearing = (
        bearing + 360.0
    ) % 360.0

    # -----------------------------------------------------
    # Move point
    # -----------------------------------------------------

    new_latitude, new_longitude = move_point(
        latitude,
        longitude,
        total_distance_km,
        bearing
    )

    # -----------------------------------------------------
    # Confidence
    # -----------------------------------------------------

    confidence = 0.75

    if current_speed > 0:
        confidence += 0.05

    if wind_speed > 0:
        confidence += 0.03

    confidence = min(
        confidence,
        0.95
    )

    return (
        new_latitude,
        new_longitude,
        environment,
        confidence
    )


# =========================================================
# GENERATE DRIFT FOR SPILL
# =========================================================

def generate_drift_for_spill(
    spill_id: str,
    spill_record: dict | None = None,
    is_new_spill: bool = False,
    environment_records: list | None = None,
    save_to_db: bool = True,
    return_details: bool = False,
    investigation_context: InvestigationContext | None = None,
):
    """
    Generate environmental predictions for a spill.

    Existing origin/historical points are preserved.

    Existing predicted points are removed.

    New environmental predictions begin from the
    latest historical observation.
    """

    # =====================================================
    # 1. GET SPILL
    # =====================================================

    if spill_record:
        # In-memory data reuse: use provided spill record to eliminate redundant Supabase SELECT
        spill = spill_record
    else:
        spill = fetch_spill_by_id(supabase, spill_id)
        if not spill:
            raise ValueError(
                f"Spill '{spill_id}' not found"
            )

    spill_uuid = spill["id"]

    # =====================================================
    # 2. GET EXISTING DRIFT POINTS
    # =====================================================

    if is_new_spill:
        # In-memory data reuse: newly created spill has no existing drift points, skip Supabase SELECT
        historical_points = []
    else:
        existing_points = fetch_all_paginated(
            lambda: (
                supabase
                .table("spill_drift_points")
                .select(
                    "id, spill_id, sequence_no, "
                    "latitude, longitude, timestamp, "
                    "path_type, model_source, confidence"
                )
                .eq("spill_id", spill_uuid)
                .order("timestamp")
                .order("id")
            )
        )

        # =====================================================
        # 3. KEEP ONLY ORIGIN + HISTORICAL
        #
        # Old predicted points are removed below.
        # =====================================================

        historical_points = [
            point
            for point in existing_points
            if point["path_type"] in (
                "origin",
                "historical"
            )
        ]

    # =====================================================
    # 4. IF NO HISTORICAL DATA EXISTS
    #
    # Create origin from spill centroid.
    # =====================================================

    disallow_synthetic = False
    allow_future_observations = True
    if investigation_context is not None:
        disallow_synthetic = investigation_context.investigation_mode in (
            InvestigationMode.LIVE,
            InvestigationMode.HISTORICAL,
        )
        allow_future_observations = (
            investigation_context.investigation_mode != InvestigationMode.LIVE
        )
        if investigation_context.reference_time is None:
            details = _build_coverage_details(
                status="degraded_unknown_reference_time",
                min_distance_km=None,
                max_distance_km=ENVIRONMENT_COVERAGE_THRESHOLD_KM,
                max_age_hours=ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS,
                age_hours=None,
            )
            return ([], "degraded_unknown_reference_time", details) if return_details else []

    if not historical_points:

        latitude = float(
            spill["centroid_latitude"]
        )

        longitude = float(
            spill["centroid_longitude"]
        )

        if investigation_context is not None and investigation_context.reference_time is not None:
            start_time = parse_timestamp(investigation_context.reference_time)
        else:
            timestamp_value = (
                spill.get("estimated_origin_at")
                or spill.get("detected_at")
            )

            if not timestamp_value:

                raise ValueError(
                    "Spill has no usable timestamp"
                )

            start_time = parse_timestamp(timestamp_value)
            if start_time is None:
                raise ValueError("Spill has no usable timestamp")

        historical_points = [
            {
                "sequence_no": 1,
                "latitude": latitude,
                "longitude": longitude,
                "timestamp": start_time.isoformat(),
                "path_type": "origin",
                "model_source": "spill-detection",
                "confidence": 0.95
            }
        ]

    # =====================================================
    # 5. FIND LAST OBSERVED POINT
    # =====================================================

    def _point_timestamp(point):
        return parse_timestamp(point["timestamp"])

    latest_historical = max(
        historical_points,
        key=_point_timestamp
    )

    current_latitude = float(
        latest_historical["latitude"]
    )

    current_longitude = float(
        latest_historical["longitude"]
    )

    current_time = _point_timestamp(
        latest_historical
    )

    # =====================================================
    # 6. NEXT SEQUENCE NUMBER
    # =====================================================

    max_sequence = max(
        int(point["sequence_no"])
        for point in historical_points
    )

    next_sequence = (
        max_sequence + 1
    )

    # =====================================================
    # 7. DELETE OLD PREDICTIONS
    #
    # This removes the previous mock prediction and
    # previous environmental predictions.
    #
    # Historical/origin points remain untouched.
    # =====================================================

    if not is_new_spill:
        (
            supabase
            .table("spill_drift_points")
            .delete()
            .eq("spill_id", spill_uuid)
            .eq("path_type", "predicted")
            .execute()
        )
    else:
        # In-memory data reuse: new spill has no previous predicted points, skip redundant Supabase DELETE
        pass

    # =====================================================
    # 8. GENERATE NEW ENVIRONMENTAL PREDICTIONS
    # =====================================================

    generated_points = []

    if environment_records is None:
        environment_records = fetch_weather_window(
            supabase,
            reference_time=current_time,
            window_hours=ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS + (PREDICTION_POINTS * STEP_HOURS),
        )
    else:
        # Per-request shared data reuse: use pre-fetched weather observations
        pass

    # Check overall environmental coverage and freshness at spill origin
    initial_env, overall_status, min_env_dist_km = get_nearest_environment(
        current_latitude,
        current_longitude,
        current_time,
        records=environment_records,
        return_status=True,
        disallow_synthetic=disallow_synthetic,
        allow_future_observations=allow_future_observations,
    )
    if overall_status == "normal" and not _has_usable_velocity_data(initial_env):
        overall_status = "degraded_invalid_environment"
        initial_env = None

    initial_age_hours = None
    if initial_env is not None:
        env_time = parse_timestamp(initial_env.get("timestamp"))
        if env_time is not None:
            initial_age_hours = abs((env_time - current_time).total_seconds()) / 3600.0

    coverage_details = _build_coverage_details(
        status=overall_status,
        min_distance_km=min_env_dist_km,
        max_distance_km=ENVIRONMENT_COVERAGE_THRESHOLD_KM,
        max_age_hours=ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS,
        age_hours=initial_age_hours,
    )

    point_model_source = (
        MODEL_SOURCE if overall_status == "normal" else MODEL_SOURCE_DEGRADED
    )

    for index in range(
        PREDICTION_POINTS
    ):

        current_time = (
            current_time
            + timedelta(
                hours=STEP_HOURS
            )
        )

        (
            new_latitude,
            new_longitude,
            environment,
            confidence
        ) = calculate_drift_step(
            current_latitude,
            current_longitude,
            current_time,
            STEP_HOURS,
            environment_records=environment_records,
            disallow_synthetic=disallow_synthetic,
            allow_future_observations=allow_future_observations,
        )

        generated_points.append(
            {
                "spill_id": spill_uuid,
                "sequence_no": next_sequence,
                "latitude": new_latitude,
                "longitude": new_longitude,
                "timestamp": current_time.isoformat(),
                "path_type": "predicted",
                "model_source": point_model_source,
                "confidence": confidence
            }
        )

        # Move to the new point for the next step
        current_latitude = new_latitude
        current_longitude = new_longitude

        next_sequence += 1

    # =====================================================
    # 9. INSERT NEW PREDICTIONS
    # =====================================================

    result_points = []
    if generated_points:

        if not save_to_db:
            result_points = generated_points
        else:
            insert_response = (
                supabase
                .table("spill_drift_points")
                .insert(generated_points)
                .execute()
            )

            if not insert_response.data:

                raise RuntimeError(
                    "Failed to save drift predictions"
                )

            result_points = insert_response.data

    if return_details:
        return result_points, overall_status, coverage_details

    return result_points


# =========================================================
# DRIFT API ENDPOINT
# =========================================================

@router.get(
    "/spills/{spill_id}/drift",
    response_model=DriftResponse,
    summary="Get drift prediction path for a spill"
)
def get_drift(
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
    # 1. FIND SPILL USING SPILL CODE
    # =====================================================

    spill_id = validate_spill_code(spill_id)
    spill = fetch_spill_by_code(supabase, spill_id)

    if not spill:

        raise HTTPException(
            status_code=404,
            detail=f"Spill '{spill_id}' not found"
        )

    spill_uuid = spill["id"]

    # =====================================================
    # 2. GET ALL DRIFT POINTS (PAGINATED)
    # =====================================================

    points = fetch_all_paginated(
        lambda: (
            supabase
            .table("spill_drift_points")
            .select(
                "id, sequence_no, latitude, "
                "longitude, timestamp, "
                "path_type"
            )
            .eq("spill_id", spill_uuid)
            .order("sequence_no")
        )
    )

    # =====================================================
    # 3. CONVERT TO API OBJECTS
    # =====================================================

    historical_path = []
    predicted_path = []

    for point in points:

        trajectory_point = TrajectoryPoint(
            latitude=float(
                point["latitude"]
            ),
            longitude=float(
                point["longitude"]
            ),
            timestamp=datetime.fromisoformat(
                str(point["timestamp"])
                .replace(
                    "Z",
                    "+00:00"
                )
            )
        )

        if point["path_type"] in (
            "origin",
            "historical"
        ):

            historical_path.append(
                trajectory_point
            )

        elif point["path_type"] == "predicted":

            predicted_path.append(
                trajectory_point
            )

    # =====================================================
    # 4. SORT PATHS
    # =====================================================

    historical_path.sort(
        key=lambda point: point.timestamp
    )

    predicted_path.sort(
        key=lambda point: point.timestamp
    )

    # =====================================================
    # 5. ORIGIN
    #
    # Use first historical/origin point if available.
    # =====================================================

    if historical_path:

        origin = Coordinates(
            latitude=historical_path[0].latitude,
            longitude=historical_path[0].longitude
        )

    else:

        origin = Coordinates(
            latitude=float(
                spill["centroid_latitude"]
            ),
            longitude=float(
                spill["centroid_longitude"]
            )
        )

    # =====================================================
    # 6. DETERMINE COVERAGE STATUS & RETURN RESPONSE
    # =====================================================

    sat_row = fetch_satellite_image_by_id(supabase, spill.get("source_image_id"))
    spill_for_ctx = dict(spill)
    if (
        not spill_for_ctx.get("detected_at")
        and not spill_for_ctx.get("estimated_origin_at")
        and not spill_for_ctx.get("reference_time")
        and historical_path
    ):
        spill_for_ctx["detected_at"] = historical_path[0].timestamp.isoformat()

    try:
        ctx = reconstruct_investigation_context_from_spill(
            spill_for_ctx,
            satellite_image_row=sat_row,
            mode_override=mode,
            reference_time_override=reference_time,
        )
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err))

    spill_time = ctx.reference_time
    ref_source = ctx.reference_time_source

    if spill_time is None:
        drift_status = "degraded_unknown_reference_time"
        matched_env = None
        min_env_dist = None
        matched_age_hours = None
    else:
        env_records_override = None
        if ctx.investigation_mode == InvestigationMode.DEMO and ctx.scenario_id:
            scenario = get_demo_scenario_by_id(ctx.scenario_id, reference_time=spill_time)
            env_records_override = scenario["environment_records"] if scenario is not None else []

        disallow_synthetic = ctx.investigation_mode in (
            InvestigationMode.LIVE,
            InvestigationMode.HISTORICAL,
        )
        allow_future = ctx.investigation_mode != InvestigationMode.LIVE
        matched_env, drift_status, min_env_dist = get_nearest_environment(
            float(spill["centroid_latitude"]),
            float(spill["centroid_longitude"]),
            spill_time,
            records=env_records_override,
            return_status=True,
            disallow_synthetic=disallow_synthetic,
            allow_future_observations=allow_future,
        )
        if drift_status == "normal" and not _has_usable_velocity_data(matched_env):
            drift_status = "degraded_invalid_environment"
            matched_env = None

        matched_age_hours = None
        if matched_env is not None:
            env_time = parse_timestamp(matched_env.get("timestamp"))
            if env_time is not None:
                matched_age_hours = abs((env_time - spill_time).total_seconds()) / 3600.0

    coverage_details = _build_coverage_details(
        status=drift_status,
        min_distance_km=min_env_dist,
        max_distance_km=ENVIRONMENT_COVERAGE_THRESHOLD_KM,
        max_age_hours=ENVIRONMENT_FRESHNESS_THRESHOLD_HOURS,
        age_hours=matched_age_hours,
    )

    return DriftResponse(
        spill_id=spill["spill_code"],
        origin=origin,
        historical_path=historical_path,
        predicted_path=predicted_path,
        status=drift_status,
        environmental_coverage=(drift_status == "normal"),
        coverage_details=coverage_details,
        investigation_mode=ctx.investigation_mode.value,
        reference_time=spill_time.isoformat() if spill_time is not None else None,
        reference_time_source=ref_source,
        data_provenance={
            "sar": ctx.metadata_source,
            "ais": ctx.ais_data_source,
            "environment": (
                matched_env.get("source")
                if matched_env is not None and matched_env.get("source")
                else ctx.environment_data_source
            ),
        },
        warnings=ctx.warnings,
    )
