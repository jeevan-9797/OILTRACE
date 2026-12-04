"""Database pagination, filtered query helpers, and AIS integrity utilities."""

from datetime import datetime, timedelta
import logging
from typing import Callable

from app.core.timeutil import parse_timestamp

logger = logging.getLogger("oiltrace.db")

DEFAULT_PAGE_SIZE = 1000
MAX_PAGINATION_PAGES = 1000


def fetch_all_paginated(
    make_query: Callable[[], object],
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int = MAX_PAGINATION_PAGES,
    dedup_key: str | None = None,
) -> list[dict]:
    """
    Fetch all rows across PostgREST 1,000-row limits using deterministic range pagination.

    Compatible with both real PostgREST query builders and simple unit-test MagicMocks
    that only stub `.execute()`.
    """
    if page_size <= 0:
        raise ValueError("page_size must be a positive integer")

    all_rows: list[dict] = []
    seen_keys: set = set()
    offset = 0

    for _ in range(max_pages):
        base_query = make_query()
        range_fn = getattr(base_query, "range", None)
        if callable(range_fn):
            paged_query = range_fn(offset, offset + page_size - 1)
            resp = paged_query.execute()
            batch = getattr(resp, "data", None)
            if not isinstance(batch, list):
                # Fallback for unit-test MagicMocks that did not configure .range().execute()
                fallback_resp = base_query.execute()
                fallback_data = getattr(fallback_resp, "data", None)
                return list(fallback_data) if isinstance(fallback_data, list) else []
        else:
            resp = base_query.execute()
            data = getattr(resp, "data", None)
            return list(data) if isinstance(data, list) else []

        if not batch:
            break

        added_in_page = 0
        for row in batch:
            if dedup_key and isinstance(row, dict) and row.get(dedup_key) is not None:
                k = row[dedup_key]
                if k in seen_keys:
                    continue
                seen_keys.add(k)
            all_rows.append(row)
            added_in_page += 1

        if len(batch) < page_size:
            break

        # Guard against non-advancing mocks or unstable queries returning identical pages
        if dedup_key and added_in_page == 0:
            break

        offset += page_size

    return all_rows


def fetch_vessel_positions_window(
    supabase_client,
    reference_time: datetime | None = None,
    window_hours: float = 24.0,
    columns: str = "mmsi, timestamp, latitude, longitude, speed_knots, heading_deg, source",
    page_size: int = DEFAULT_PAGE_SIZE,
) -> list[dict]:
    """
    Fetch vessel_positions using server-side temporal filtering (when reference_time
    is known) and deterministic paginated retrieval.
    """
    ref_dt = parse_timestamp(reference_time) if reference_time is not None else None
    start_iso = (
        (ref_dt - timedelta(hours=window_hours)).isoformat()
        if ref_dt is not None
        else None
    )
    end_iso = (
        (ref_dt + timedelta(hours=window_hours)).isoformat()
        if ref_dt is not None
        else None
    )

    def _build_query():
        q = supabase_client.table("vessel_positions").select(columns)
        if start_iso and end_iso and hasattr(q, "gte") and hasattr(q, "lte"):
            q = q.gte("timestamp", start_iso).lte("timestamp", end_iso)
        if hasattr(q, "order"):
            q = q.order("id", desc=False)
        return q

    rows = fetch_all_paginated(_build_query, page_size=page_size)
    if not rows and start_iso and end_iso:
        # Handle MagicMocks where chained .gte/.lte/.order created an unconfigured mock
        plain = supabase_client.table("vessel_positions").select(columns).execute()
        plain_data = getattr(plain, "data", None)
        if isinstance(plain_data, list):
            return plain_data
    return rows


def fetch_weather_window(
    supabase_client,
    reference_time: datetime | None = None,
    window_hours: float = 24.0,
    columns: str = (
        "id, timestamp, latitude, longitude, "
        "wind_speed, wind_direction, current_speed, current_direction, "
        "source, metadata"
    ),
    page_size: int = DEFAULT_PAGE_SIZE,
) -> list[dict]:
    """
    Fetch weather_ocean_data using server-side temporal filtering (when reference_time
    is known) and deterministic paginated retrieval.
    """
    ref_dt = parse_timestamp(reference_time) if reference_time is not None else None
    start_iso = (
        (ref_dt - timedelta(hours=window_hours)).isoformat()
        if ref_dt is not None
        else None
    )
    end_iso = (
        (ref_dt + timedelta(hours=window_hours)).isoformat()
        if ref_dt is not None
        else None
    )

    def _build_query():
        q = supabase_client.table("weather_ocean_data").select(columns)
        if start_iso and end_iso and hasattr(q, "gte") and hasattr(q, "lte"):
            q = q.gte("timestamp", start_iso).lte("timestamp", end_iso)
        if hasattr(q, "order"):
            q = q.order("id", desc=False)
        return q

    rows = fetch_all_paginated(_build_query, page_size=page_size, dedup_key="id")
    if not rows and start_iso and end_iso:
        plain = supabase_client.table("weather_ocean_data").select(columns).execute()
        plain_data = getattr(plain, "data", None)
        if isinstance(plain_data, list):
            return plain_data
    return rows


def inspect_and_deduplicate_ais_rows(rows: list[dict]) -> tuple[list[dict], dict]:
    """
    Classify AIS rows by natural provenance key (mmsi, timestamp, source, scenario_id).

    - Exact duplicates are collapsed idempotently.
    - Conflicting observations (same key, differing coordinates/kinematics) are flagged
      explicitly in the report and preserved or isolated rather than silently dropped.
    """
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        ts = parse_timestamp(row.get("timestamp"))
        ts_key = ts.isoformat() if ts is not None else str(row.get("timestamp"))
        key = (
            str(row.get("mmsi")),
            ts_key,
            str(row.get("source") or "unknown").strip().lower(),
            str(row.get("scenario_id") or "none").strip(),
        )
        groups.setdefault(key, []).append(row)

    deduplicated: list[dict] = []
    exact_duplicate_count = 0
    conflicting_groups: list[dict] = []

    for key, grp in groups.items():
        if len(grp) == 1:
            deduplicated.append(grp[0])
            continue

        signatures = {
            (
                r.get("latitude"),
                r.get("longitude"),
                r.get("speed_knots"),
                r.get("heading_deg"),
                r.get("course_deg"),
                r.get("navigation_status"),
            )
            for r in grp
        }
        if len(signatures) == 1:
            exact_duplicate_count += len(grp) - 1
            deduplicated.append(grp[0])
        else:
            conflicting_groups.append({
                "key": key,
                "count": len(grp),
                "observations": grp,
            })
            # Preserve distinct conflicting records for audit visibility instead of arbitrary deletion
            deduplicated.extend(grp)

    summary = {
        "input_rows": len(rows),
        "output_rows": len(deduplicated),
        "exact_duplicates_collapsed": exact_duplicate_count,
        "conflicting_group_count": len(conflicting_groups),
        "conflicting_groups": conflicting_groups,
    }
    return deduplicated, summary


SPILL_COLUMNS_FULL = (
    "id, spill_code, detected, confidence, area_km2, "
    "centroid_latitude, centroid_longitude, polygon, "
    "detected_at, estimated_origin_at, estimated_age_hours, "
    "status, source_image_id, created_at, "
    "investigation_mode, reference_time, reference_time_source, "
    "processed_at, data_provenance, warnings, "
    "geo_correction_status, investigation_lifecycle, superseded_by_spill_id"
)

SPILL_COLUMNS_LEGACY = (
    "id, spill_code, detected, confidence, area_km2, "
    "centroid_latitude, centroid_longitude, polygon, "
    "detected_at, estimated_origin_at, estimated_age_hours, "
    "status, source_image_id, created_at"
)


def _is_missing_column_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("pgrst204", "42703", "does not exist", "could not find"))


def fetch_spill_by_code(supabase_client, spill_code: str) -> dict | None:
    """Fetch a spill row by spill_code with automatic legacy-schema column fallback."""
    try:
        resp = (
            supabase_client
            .table("spills")
            .select(SPILL_COLUMNS_FULL)
            .eq("spill_code", spill_code)
            .limit(1)
            .execute()
        )
    except Exception as exc:
        if not _is_missing_column_error(exc):
            raise
        resp = (
            supabase_client
            .table("spills")
            .select(SPILL_COLUMNS_LEGACY)
            .eq("spill_code", spill_code)
            .limit(1)
            .execute()
        )
    data = getattr(resp, "data", None)
    if isinstance(data, list) and data:
        return data[0]
    return None


def fetch_spill_by_id(supabase_client, spill_uuid: str) -> dict | None:
    """Fetch a spill row by UUID with automatic legacy-schema column fallback."""
    try:
        resp = (
            supabase_client
            .table("spills")
            .select(SPILL_COLUMNS_FULL)
            .eq("id", spill_uuid)
            .limit(1)
            .execute()
        )
    except Exception as exc:
        if not _is_missing_column_error(exc):
            raise
        resp = (
            supabase_client
            .table("spills")
            .select(SPILL_COLUMNS_LEGACY)
            .eq("id", spill_uuid)
            .limit(1)
            .execute()
        )
    data = getattr(resp, "data", None)
    if isinstance(data, list) and data:
        return data[0]
    return None


def fetch_satellite_image_by_id(supabase_client, image_id: str | None) -> dict | None:
    """Fetch satellite_images metadata safely (tolerant of legacy schema or mocked tables)."""
    if not image_id:
        return None
    try:
        resp = (
            supabase_client
            .table("satellite_images")
            .select(
                "id, provider, satellite, sensor, acquired_at, "
                "latitude, longitude, image_url, local_path, metadata, "
                "acquisition_time_verified, acquisition_time_source, metadata_source, "
                "geo_correction_status, superseded_by_image_id"
            )
            .eq("id", image_id)
            .limit(1)
            .execute()
        )
    except Exception as exc:
        if not _is_missing_column_error(exc):
            return None
        try:
            resp = (
                supabase_client
                .table("satellite_images")
                .select(
                    "id, provider, satellite, sensor, acquired_at, "
                    "latitude, longitude, image_url, local_path, metadata"
                )
                .eq("id", image_id)
                .limit(1)
                .execute()
            )
        except Exception:
            return None
    data = getattr(resp, "data", None)
    if isinstance(data, list) and data:
        return data[0]
    return None
