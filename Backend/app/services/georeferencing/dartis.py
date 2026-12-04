import csv
from pathlib import Path
import threading

from pyproj import Geod


GEOD = Geod(ellps="WGS84")


METADATA_PATH = (
    Path(__file__).resolve().parents[3]
    / "data"
    / "image_geospatial_metadata.csv"
)

ACQUISITION_METADATA_PATH = (
    Path(__file__).resolve().parents[3]
    / "data"
    / "image_acquisition_metadata.csv"
)


_CATALOG_LOCK = threading.Lock()
_ACQ_CACHE: dict = {"sig": None, "rows": {}}
_GEO_CACHE: dict = {"sig": None, "rows": {}}


def _file_signature(path: Path):
    try:
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _get_acquisition_index() -> dict[str, dict]:
    """Load and cache acquisition metadata keyed by (mtime_ns, size) for O(1) lookup."""
    default_exists = ACQUISITION_METADATA_PATH.exists()
    if not default_exists:
        return {}
    sig = _file_signature(ACQUISITION_METADATA_PATH)
    with _CATALOG_LOCK:
        if _ACQ_CACHE["sig"] == sig and sig is not None:
            return _ACQ_CACHE["rows"]
        index: dict[str, dict] = {}
        with open(ACQUISITION_METADATA_PATH, "r", encoding="utf-8", newline="") as handle:
            for acq_row in csv.DictReader(handle):
                img = str(acq_row.get("image", "") or "").strip()
                if not img or img in index:
                    continue
                raw_acq = str(acq_row.get("acquired_at", "") or "").strip()
                verified_raw = str(acq_row.get("acquisition_time_verified", "") or "").strip().lower()
                verified = verified_raw in ("true", "1", "yes") and bool(raw_acq)
                index[img] = {
                    "acquired_at": raw_acq if verified else None,
                    "acquisition_time_source": (
                        str(acq_row.get("acquisition_time_source", "") or "").strip() or "unknown"
                    ),
                    "acquisition_time_verified": verified,
                    "metadata_source": (
                        str(acq_row.get("metadata_source", "") or "").strip()
                        or "Backend/data/image_acquisition_metadata.csv"
                    ),
                }
        _ACQ_CACHE["sig"] = sig
        _ACQ_CACHE["rows"] = index
        return index


def _get_geospatial_index() -> dict[str, dict]:
    """Load and cache DARTIS geospatial catalog keyed by (mtime_ns, size) for O(1) lookup."""
    if not METADATA_PATH.exists():
        raise FileNotFoundError(
            f"DARTIS metadata file not found: {METADATA_PATH}"
        )
    sig = _file_signature(METADATA_PATH)
    with _CATALOG_LOCK:
        if _GEO_CACHE["sig"] == sig and sig is not None:
            return _GEO_CACHE["rows"]
        index: dict[str, dict] = {}
        with open(METADATA_PATH, "r", encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                img = str(row.get("image", "") or "").strip()
                if not img or img in index:
                    continue
                index[img] = {
                    "width": int(row["width"]),
                    "height": int(row["height"]),
                    "ul": (float(row["ul_lon"]), float(row["ul_lat"])),
                    "ur": (float(row["ur_lon"]), float(row["ur_lat"])),
                    "br": (float(row["br_lon"]), float(row["br_lat"])),
                    "bl": (float(row["bl_lon"]), float(row["bl_lat"])),
                }
        _GEO_CACHE["sig"] = sig
        _GEO_CACHE["rows"] = index
        return index


def _lookup_acquisition_metadata(image_name: str) -> dict:
    """Return verified acquisition metadata if present in the acquisition catalog."""
    default = {
        "acquired_at": None,
        "acquisition_time_source": "unknown",
        "acquisition_time_verified": False,
        "metadata_source": "Backend/data/image_geospatial_metadata.csv",
    }
    index = _get_acquisition_index()
    match = index.get(image_name)
    return dict(match) if match is not None else default


def get_image_metadata(image_name: str) -> dict:
    """
    Find DARTIS geographic metadata for an image.

    The CSV stores longitude and latitude separately.

    Internally corners are returned as:
        (longitude, latitude)

    DARTIS corner order:
        UL = top-left
        UR = top-right
        BR = bottom-right
        BL = bottom-left
    """

    geo_index = _get_geospatial_index()
    base = geo_index.get(image_name)
    if base is None:
        raise ValueError(
            f"No DARTIS metadata found for image: {image_name}"
        )

    acq_info = _lookup_acquisition_metadata(image_name)

    return {
        **base,
        "acquired_at": acq_info["acquired_at"],
        "acquisition_time_source": acq_info["acquisition_time_source"],
        "acquisition_time_verified": acq_info["acquisition_time_verified"],
        "metadata_source": acq_info["metadata_source"],
    }


def pixel_to_geo(
    x: float,
    y: float,
    width: int,
    height: int,
    corners: dict
):
    """
    Convert image pixel coordinates to
    [latitude, longitude].

    corners are stored internally as:
        (longitude, latitude)
    """

    u = x / (width - 1)
    v = y / (height - 1)

    ul_lon, ul_lat = corners["ul"]
    ur_lon, ur_lat = corners["ur"]
    br_lon, br_lat = corners["br"]
    bl_lon, bl_lat = corners["bl"]

    lon = (
        (1 - u) * (1 - v) * ul_lon
        + u * (1 - v) * ur_lon
        + u * v * br_lon
        + (1 - u) * v * bl_lon
    )

    lat = (
        (1 - u) * (1 - v) * ul_lat
        + u * (1 - v) * ur_lat
        + u * v * br_lat
        + (1 - u) * v * bl_lat
    )

    return [
        float(lat),
        float(lon)
    ]


def polygon_pixels_to_geo(
    polygon,
    width: int,
    height: int,
    corners: dict
):
    """
    Convert a YOLO polygon from pixel coordinates
    to geographic [latitude, longitude] coordinates.
    """

    if not polygon:
        return None

    return [
        pixel_to_geo(
            x,
            y,
            width,
            height,
            corners
        )
        for x, y in polygon
    ]


def calculate_polygon_area_km2(polygon_geo):
    """
    Calculate geodesic polygon area in km².

    polygon_geo format:
        [
            [latitude, longitude],
            ...
        ]
    """

    if not polygon_geo or len(polygon_geo) < 3:
        return None

    lats = [
        point[0]
        for point in polygon_geo
    ]

    lons = [
        point[1]
        for point in polygon_geo
    ]

    area_m2, _ = GEOD.polygon_area_perimeter(
        lons,
        lats
    )

    return float(
        abs(area_m2) / 1_000_000
    )


def validate_metadata_catalog(
    geo_csv_path: Path | None = None,
    acq_csv_path: Path | None = None,
) -> dict:
    """
    Validate authoritative DARTIS geospatial and acquisition metadata catalogs.

    Checks filename uniqueness, dimensions, WGS84 corner bounds, and consistency
    between geospatial and acquisition CSVs.
    """
    geo_path = geo_csv_path or METADATA_PATH
    acq_path = acq_csv_path or ACQUISITION_METADATA_PATH

    if not geo_path.exists():
        raise FileNotFoundError(f"Geospatial metadata CSV not found: {geo_path}")

    with open(geo_path, "r", encoding="utf-8", newline="") as handle:
        geo_rows = list(csv.DictReader(handle))

    seen_names: set[str] = set()
    duplicate_filenames: list[str] = []
    for row in geo_rows:
        img = str(row.get("image", "") or "")
        if img in seen_names:
            duplicate_filenames.append(img)
        seen_names.add(img)

    invalid_rows = []
    for idx, row in enumerate(geo_rows):
        width = int(row["width"])
        height = int(row["height"])
        if width <= 0 or height <= 0:
            invalid_rows.append({"row": int(idx), "image": str(row["image"]), "reason": "non_positive_dimensions"})
            continue
        for corner in ("ul", "ur", "br", "bl"):
            lon = float(row[f"{corner}_lon"])
            lat = float(row[f"{corner}_lat"])
            if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
                invalid_rows.append({"row": int(idx), "image": str(row["image"]), "reason": f"invalid_{corner}_coords"})
                break

    acq_mismatches = []
    if acq_path.exists():
        with open(acq_path, "r", encoding="utf-8", newline="") as handle:
            acq_names = {str(r.get("image", "") or "") for r in csv.DictReader(handle)}
        geo_names = seen_names
        if geo_names != acq_names:
            acq_mismatches.append({
                "missing_in_acq": sorted(geo_names - acq_names),
                "extra_in_acq": sorted(acq_names - geo_names),
            })

    return {
        "valid": not duplicate_filenames and not invalid_rows and not acq_mismatches,
        "total_rows": int(len(geo_rows)),
        "duplicate_filenames": duplicate_filenames,
        "invalid_rows": invalid_rows,
        "acquisition_mismatches": acq_mismatches,
    }