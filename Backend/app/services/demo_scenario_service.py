"""Deterministic synthetic demonstration scenario provider.

Provides isolated, explicitly labeled synthetic AIS and marine weather/ocean
fixtures for configured demonstration SAR scenes without mutating the database
or mixing synthetic vessels into live/historical investigations.
"""

from datetime import datetime, timedelta, timezone

SYNTHETIC_DEMO_SOURCE = "synthetic_demo"
DEMO_SCENARIO_CLOCK = datetime(2026, 9, 26, 12, 0, 0, tzinfo=timezone.utc)


def _build_oc0001_scenario(reference_time: datetime) -> dict:
    """Build deterministic Eastern Mediterranean / Levantine Basin fixture aligned to oc-0001.jpg (~34.45°N, 35.80°E)."""
    vessels = {
        "211234567": {
            "mmsi": 211234567,
            "name": "VESSEL ALPHA",
            "imo_number": "IMO9245671",
            "vessel_type": "Tanker - Crude Oil",
            "flag": "Panama",
            "length_m": 244.5,
            "width_m": 42.0,
        },
        "355987654": {
            "mmsi": 355987654,
            "name": "VESSEL BRAVO",
            "imo_number": "IMO9432190",
            "vessel_type": "Cargo - Container",
            "flag": "Liberia",
            "length_m": 182.0,
            "width_m": 28.5,
        },
        "412876543": {
            "mmsi": 412876543,
            "name": "VESSEL CHARLIE",
            "imo_number": "IMO9318724",
            "vessel_type": "Bulk Carrier",
            "flag": "Marshall Islands",
            "length_m": 225.0,
            "width_m": 32.2,
        },
        "538009876": {
            "mmsi": 538009876,
            "name": "VESSEL DELTA",
            "imo_number": "IMO9518820",
            "vessel_type": "Tug / Offshore Support",
            "flag": "Cyprus",
            "length_m": 65.0,
            "width_m": 15.0,
        },
    }

    vessel_names = {mmsi: info["name"] for mmsi, info in vessels.items()}

    vessel_positions = {
        "211234567": [
            {
                "mmsi": 211234567,
                "timestamp": (reference_time - timedelta(minutes=90)).isoformat(),
                "latitude": 34.4720,
                "longitude": 35.7890,
                "speed_knots": 13.8,
                "heading_deg": 135.0,
                "course_deg": 135.0,
                "navigation_status": "Under way using engine",
                "source": SYNTHETIC_DEMO_SOURCE,
            },
            {
                "mmsi": 211234567,
                "timestamp": (reference_time - timedelta(minutes=60)).isoformat(),
                "latitude": 34.4650,
                "longitude": 35.7940,
                "speed_knots": 8.5,
                "heading_deg": 135.0,
                "course_deg": 135.0,
                "navigation_status": "Under way using engine",
                "source": SYNTHETIC_DEMO_SOURCE,
            },
            {
                "mmsi": 211234567,
                "timestamp": (reference_time - timedelta(minutes=30)).isoformat(),
                "latitude": 34.4580,
                "longitude": 35.7990,
                "speed_knots": 5.2,
                "heading_deg": 135.0,
                "course_deg": 135.0,
                "navigation_status": "Under way using engine",
                "source": SYNTHETIC_DEMO_SOURCE,
            },
            {
                "mmsi": 211234567,
                "timestamp": (reference_time - timedelta(minutes=5)).isoformat(),
                "latitude": 34.4480,
                "longitude": 35.8010,
                "speed_knots": 12.4,
                "heading_deg": 135.0,
                "course_deg": 135.0,
                "navigation_status": "Under way using engine",
                "source": SYNTHETIC_DEMO_SOURCE,
            },
        ],
        "355987654": [
            {
                "mmsi": 355987654,
                "timestamp": (reference_time - timedelta(minutes=180)).isoformat(),
                "latitude": 34.5950,
                "longitude": 35.6400,
                "speed_knots": 16.5,
                "heading_deg": 100.0,
                "course_deg": 100.0,
                "navigation_status": "Under way using engine",
                "source": SYNTHETIC_DEMO_SOURCE,
            },
            {
                "mmsi": 355987654,
                "timestamp": (reference_time - timedelta(minutes=120)).isoformat(),
                "latitude": 34.5850,
                "longitude": 35.6800,
                "speed_knots": 16.5,
                "heading_deg": 100.0,
                "course_deg": 100.0,
                "navigation_status": "Under way using engine",
                "source": SYNTHETIC_DEMO_SOURCE,
            },
            {
                "mmsi": 355987654,
                "timestamp": (reference_time - timedelta(minutes=60)).isoformat(),
                "latitude": 34.5750,
                "longitude": 35.7200,
                "speed_knots": 16.5,
                "heading_deg": 100.0,
                "course_deg": 100.0,
                "navigation_status": "Under way using engine",
                "source": SYNTHETIC_DEMO_SOURCE,
            },
        ],
        "412876543": [
            {
                "mmsi": 412876543,
                "timestamp": (reference_time - timedelta(minutes=300)).isoformat(),
                "latitude": 34.3100,
                "longitude": 35.4100,
                "speed_knots": 11.5,
                "heading_deg": 75.0,
                "course_deg": 75.0,
                "navigation_status": "Under way using engine",
                "source": SYNTHETIC_DEMO_SOURCE,
            },
            {
                "mmsi": 412876543,
                "timestamp": (reference_time - timedelta(minutes=240)).isoformat(),
                "latitude": 34.3200,
                "longitude": 35.4700,
                "speed_knots": 11.4,
                "heading_deg": 75.0,
                "course_deg": 75.0,
                "navigation_status": "Under way using engine",
                "source": SYNTHETIC_DEMO_SOURCE,
            },
            {
                "mmsi": 412876543,
                "timestamp": (reference_time - timedelta(minutes=180)).isoformat(),
                "latitude": 34.3300,
                "longitude": 35.5300,
                "speed_knots": 11.2,
                "heading_deg": 75.0,
                "course_deg": 75.0,
                "navigation_status": "Under way using engine",
                "source": SYNTHETIC_DEMO_SOURCE,
            },
        ],
        "538009876": [
            {
                "mmsi": 538009876,
                "timestamp": (reference_time - timedelta(minutes=120)).isoformat(),
                "latitude": 34.6500,
                "longitude": 33.0500,
                "speed_knots": 2.1,
                "heading_deg": 0.0,
                "course_deg": 0.0,
                "navigation_status": "Under way using engine",
                "source": SYNTHETIC_DEMO_SOURCE,
            }
        ],
    }

    environment_records = [
        {
            "id": "demo-levantine-oc0001-1",
            "timestamp": (reference_time - timedelta(minutes=30)).isoformat(),
            "latitude": 34.4500,
            "longitude": 35.7800,
            "wind_speed": 11.0,
            "wind_direction": 290.0,
            "current_speed": 0.7,
            "current_direction": 115.0,
            "source": SYNTHETIC_DEMO_SOURCE,
            "metadata": {
                "scenario": "oc-0001.jpg",
                "synthetic": True,
                "region": "Eastern Mediterranean / Levantine Basin (oc-0001 Footprint)",
            },
        }
    ]

    return {
        "scenario_id": "demo_oc_0001_levantine",
        "image_name": "oc-0001.jpg",
        "reference_time": reference_time,
        "vessel_positions": vessel_positions,
        "vessel_names": vessel_names,
        "vessel_details": vessels,
        "environment_records": environment_records,
    }


DEMO_SCENARIO_BUILDERS = {
    "oc-0001.jpg": _build_oc0001_scenario,
}

DEMO_SCENARIO_IDS = {
    "oc-0001.jpg": "demo_oc_0001_levantine",
}

DEMO_SCENARIO_BY_ID = {
    "demo_oc_0001_levantine": _build_oc0001_scenario,
    # Legacy alias retained for previously stored pre-Phase-5 demo investigations
    "demo_oc_0001_cyprus": _build_oc0001_scenario,
}


def has_demo_scenario(image_name: str | None) -> bool:
    if not image_name:
        return False
    return image_name in DEMO_SCENARIO_BUILDERS


def get_demo_scenario_id(image_name: str | None) -> str | None:
    if not image_name:
        return None
    return DEMO_SCENARIO_IDS.get(image_name)


def get_demo_scenario_by_id(
    scenario_id: str | None,
    reference_time: datetime | None = None,
) -> dict | None:
    """Reconstruct a deterministic demo scenario by its stored scenario_id."""
    if not scenario_id or scenario_id not in DEMO_SCENARIO_BY_ID:
        return None
    ref = reference_time or DEMO_SCENARIO_CLOCK
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)
    return DEMO_SCENARIO_BY_ID[scenario_id](ref)


def get_demo_scenario(
    image_name: str | None,
    reference_time: datetime | None = None,
) -> dict | None:
    """Return an isolated synthetic demo fixture for image_name, or None if unconfigured."""
    if not has_demo_scenario(image_name):
        return None
    ref = reference_time or DEMO_SCENARIO_CLOCK
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)
    return DEMO_SCENARIO_BUILDERS[image_name](ref)
