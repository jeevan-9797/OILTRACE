"""Single source of truth for OILTRACE investigation modes, reference timestamps, and provenance."""

from datetime import datetime, timezone
from enum import Enum
import os
import uuid
from pydantic import BaseModel, Field

from app.core.timeutil import parse_timestamp
from app.services.demo_scenario_service import (
    DEMO_SCENARIO_CLOCK,
    SYNTHETIC_DEMO_SOURCE,
    get_demo_scenario_id,
    has_demo_scenario,
)


SYNTHETIC_AIS_SOURCES = frozenset({"sample_ais", "synthetic_demo", "mock"})
SYNTHETIC_ENV_SOURCES = frozenset({"synthetic_demo", "mock"})

# Live external feeds are not integrated yet; kept explicit and configurable for future providers.
LIVE_AIS_PROVIDER_CONFIGURED = os.getenv("OILTRACE_LIVE_AIS_ENABLED", "false").lower() == "true"
LIVE_ENV_PROVIDER_CONFIGURED = os.getenv("OILTRACE_LIVE_ENV_ENABLED", "false").lower() == "true"


class InvestigationMode(str, Enum):
    DEMO = "demo"
    HISTORICAL = "historical"
    LIVE = "live"
    LEGACY = "legacy"


class InvestigationContext(BaseModel):
    investigation_id: str
    investigation_mode: InvestigationMode
    reference_time: datetime | None = None
    reference_time_source: str
    acquisition_time: datetime | None = None
    acquisition_time_verified: bool = False
    processed_at: datetime
    estimated_release_time: datetime | None = None
    ais_data_source: str
    environment_data_source: str
    metadata_source: str
    scenario_id: str | None = None
    is_simulated: bool = False
    warnings: list[str] = Field(default_factory=list)

    def to_provenance_dict(
        self,
        ais_status: str | None = None,
        environmental_status: str | None = None,
    ) -> dict:
        payload = {
            "investigation_id": self.investigation_id,
            "investigation_mode": self.investigation_mode.value,
            "reference_time": (
                self.reference_time.isoformat() if self.reference_time is not None else None
            ),
            "reference_time_source": self.reference_time_source,
            "acquisition_time": (
                self.acquisition_time.isoformat() if self.acquisition_time is not None else None
            ),
            "acquisition_time_verified": self.acquisition_time_verified,
            "processed_at": self.processed_at.isoformat(),
            "estimated_release_time": (
                self.estimated_release_time.isoformat()
                if self.estimated_release_time is not None
                else None
            ),
            "data_provenance": {
                "sar": self.metadata_source,
                "ais": self.ais_data_source,
                "environment": self.environment_data_source,
            },
            "scenario_id": self.scenario_id,
            "is_simulated": self.is_simulated,
            "warnings": list(self.warnings),
        }
        if ais_status is not None:
            payload["ais_status"] = ais_status
        if environmental_status is not None:
            payload["environmental_status"] = environmental_status
        return payload


def parse_investigation_mode(mode: str | InvestigationMode | None) -> InvestigationMode:
    """Validate investigation mode; omitted mode defaults safely to LIVE (never synthetic)."""
    if mode is None or (isinstance(mode, str) and not mode.strip()):
        return InvestigationMode.LIVE
    if isinstance(mode, InvestigationMode):
        if mode == InvestigationMode.LEGACY:
            raise ValueError("Investigation mode 'legacy' cannot be requested for new detections.")
        return mode
    normalized = str(mode).strip().lower()
    if normalized == InvestigationMode.LEGACY.value:
        raise ValueError("Investigation mode 'legacy' cannot be requested for new detections.")
    try:
        return InvestigationMode(normalized)
    except ValueError as exc:
        valid = ", ".join(m.value for m in (InvestigationMode.DEMO, InvestigationMode.HISTORICAL, InvestigationMode.LIVE))
        raise ValueError(f"Invalid investigation mode '{mode}'. Supported modes: {valid}") from exc


def resolve_investigation_context(
    mode: str | InvestigationMode | None = None,
    image_name: str | None = None,
    metadata: dict | None = None,
    reference_time: str | datetime | None = None,
    estimated_release_time: str | datetime | None = None,
    processed_at: datetime | None = None,
    investigation_id: str | None = None,
) -> InvestigationContext:
    """Resolve and validate the single investigation context across detection, drift, and attribution."""
    resolved_mode = parse_investigation_mode(mode)
    now_utc = parse_timestamp(processed_at) if processed_at is not None else datetime.now(timezone.utc)
    if now_utc is None:
        raise ValueError("Invalid processed_at timestamp")

    inv_id = investigation_id or f"INV-{uuid.uuid4().hex[:10].upper()}"
    meta = metadata or {}
    metadata_source = str(meta.get("metadata_source") or "DARTIS")

    acq_verified = bool(meta.get("acquisition_time_verified", False))
    raw_acq = meta.get("acquired_at")
    acq_dt = parse_timestamp(raw_acq) if raw_acq is not None and raw_acq != "" else None
    if raw_acq not in (None, "") and acq_dt is None:
        raise ValueError(f"Invalid acquisition timestamp in metadata: {raw_acq!r}")
    if acq_dt is None:
        acq_verified = False

    parsed_release_dt = None
    if estimated_release_time not in (None, ""):
        parsed_release_dt = parse_timestamp(estimated_release_time)
        if parsed_release_dt is None:
            raise ValueError(f"Invalid estimated_release_time: {estimated_release_time!r}")

    parsed_explicit_ref = None
    if reference_time not in (None, ""):
        parsed_explicit_ref = parse_timestamp(reference_time)
        if parsed_explicit_ref is None:
            raise ValueError(f"Invalid reference_time timestamp: {reference_time!r}")

    warnings: list[str] = []

    if resolved_mode == InvestigationMode.DEMO:
        if has_demo_scenario(image_name):
            ref_dt = parsed_explicit_ref or DEMO_SCENARIO_CLOCK
            ref_source = (
                "explicit_demo_reference_time"
                if parsed_explicit_ref is not None
                else "demo_scenario_clock"
            )
            ais_source = SYNTHETIC_DEMO_SOURCE
            env_source = SYNTHETIC_DEMO_SOURCE
            warnings.append(
                "Demonstration mode: using deterministic SYNTHETIC_DEMO AIS and environmental fixtures."
            )
        else:
            ref_dt = parsed_explicit_ref
            ref_source = (
                "explicit_demo_reference_time"
                if parsed_explicit_ref is not None
                else "no_configured_demo_scenario"
            )
            ais_source = "none"
            env_source = "none"
            warnings.append(
                f"No configured demo scenario exists for image '{image_name or 'unknown'}'; "
                "synthetic vessel and environmental fixtures were not generated."
            )
        if not acq_verified:
            warnings.append(
                "SAR image acquisition time is unverified/unknown in local metadata; "
                "demo scenario uses a deterministic scenario clock."
            )
        return InvestigationContext(
            investigation_id=inv_id,
            investigation_mode=resolved_mode,
            reference_time=ref_dt,
            reference_time_source=ref_source,
            acquisition_time=acq_dt,
            acquisition_time_verified=acq_verified,
            processed_at=now_utc,
            estimated_release_time=parsed_release_dt,
            ais_data_source=ais_source,
            environment_data_source=env_source,
            metadata_source=metadata_source,
            scenario_id=get_demo_scenario_id(image_name) if has_demo_scenario(image_name) else None,
            is_simulated=True,
            warnings=warnings,
        )

    if resolved_mode == InvestigationMode.HISTORICAL:
        if parsed_release_dt is not None:
            ref_dt = parsed_release_dt
            ref_source = "estimated_release_time"
        elif acq_verified and acq_dt is not None:
            ref_dt = acq_dt
            ref_source = str(meta.get("acquisition_time_source") or "verified_satellite_acquisition")
        elif parsed_explicit_ref is not None:
            ref_dt = parsed_explicit_ref
            ref_source = "explicit_event_reference_time"
            if not acq_verified:
                warnings.append(
                    "Satellite acquisition time is unverified/unknown; using explicitly supplied event reference_time."
                )
        else:
            ref_dt = None
            ref_source = "unknown"
            warnings.append(
                "Historical investigation has unknown/unverified acquisition time and no explicit reference_time; "
                "temporal AIS attribution and environmental correlation skipped."
            )

        return InvestigationContext(
            investigation_id=inv_id,
            investigation_mode=resolved_mode,
            reference_time=ref_dt,
            reference_time_source=ref_source,
            acquisition_time=acq_dt,
            acquisition_time_verified=acq_verified,
            processed_at=now_utc,
            estimated_release_time=parsed_release_dt,
            ais_data_source="historical_ais",
            environment_data_source="historical_environment",
            metadata_source=metadata_source,
            is_simulated=False,
            warnings=warnings,
        )

    # LIVE mode
    if parsed_release_dt is not None:
        ref_dt = parsed_release_dt
        ref_source = "estimated_release_time"
    elif acq_verified and acq_dt is not None:
        ref_dt = acq_dt
        ref_source = str(meta.get("acquisition_time_source") or "verified_satellite_acquisition")
    elif parsed_explicit_ref is not None:
        ref_dt = parsed_explicit_ref
        ref_source = "explicit_live_reference_time"
    else:
        ref_dt = now_utc
        ref_source = "processing_time_unverified_acquisition"
        warnings.append(
            "SAR image acquisition time is unverified/unknown; live mode defaulted reference_time to processing time."
        )

    if not LIVE_AIS_PROVIDER_CONFIGURED:
        warnings.append(
            "Live AIS provider is not configured; synthetic sample_ais records are excluded in live mode."
        )
    if not LIVE_ENV_PROVIDER_CONFIGURED:
        warnings.append(
            "Live environmental provider is not configured; synthetic/stale weather records are excluded in live mode."
        )

    return InvestigationContext(
        investigation_id=inv_id,
        investigation_mode=resolved_mode,
        reference_time=ref_dt,
        reference_time_source=ref_source,
        acquisition_time=acq_dt,
        acquisition_time_verified=acq_verified,
        processed_at=now_utc,
        estimated_release_time=parsed_release_dt,
        ais_data_source="live_ais" if LIVE_AIS_PROVIDER_CONFIGURED else "unavailable",
        environment_data_source="live_environment" if LIVE_ENV_PROVIDER_CONFIGURED else "unavailable",
        metadata_source=metadata_source,
        is_simulated=False,
        warnings=warnings,
    )


def reconstruct_investigation_context_from_spill(
    spill_row: dict,
    satellite_image_row: dict | None = None,
    mode_override: str | None = None,
    reference_time_override: str | datetime | None = None,
) -> InvestigationContext:
    """
    Reconstruct an InvestigationContext from a persisted `spills` row (and optional
    `satellite_images` row).

    - Stored Phase 2+ rows preserve their exact `investigation_mode`, `reference_time`,
      `processed_at`, `data_provenance`, `scenario_id`, and `warnings` across restarts.
    - Legacy pre-Phase-2 rows lacking `investigation_mode` are explicitly classified as
      `InvestigationMode.LEGACY` (never silently reclassified as `live`).
    """
    sat_meta = (satellite_image_row or {}).get("metadata") or {}
    if not isinstance(sat_meta, dict):
        sat_meta = {}

    if mode_override is not None or reference_time_override is not None:
        return resolve_investigation_context(
            mode=mode_override or spill_row.get("investigation_mode") or InvestigationMode.HISTORICAL,
            image_name=(satellite_image_row or {}).get("local_path"),
            metadata={
                "acquired_at": (satellite_image_row or {}).get("acquired_at"),
                "acquisition_time_verified": (
                    (satellite_image_row or {}).get("acquisition_time_verified")
                    if (satellite_image_row or {}).get("acquisition_time_verified") is not None
                    else sat_meta.get("acquisition_time_verified", False)
                ),
                "acquisition_time_source": (
                    (satellite_image_row or {}).get("acquisition_time_source")
                    or sat_meta.get("acquisition_time_source", "unknown")
                ),
                "metadata_source": (
                    (satellite_image_row or {}).get("metadata_source")
                    or sat_meta.get("metadata_source")
                    or "DARTIS"
                ),
            },
            reference_time=(
                reference_time_override
                or spill_row.get("reference_time")
                or spill_row.get("detected_at")
            ),
            estimated_release_time=spill_row.get("estimated_origin_at"),
            processed_at=parse_timestamp(
                spill_row.get("processed_at") or spill_row.get("detected_at")
            ),
        )

    stored_mode_raw = spill_row.get("investigation_mode")
    stored_prov = spill_row.get("data_provenance")
    if not isinstance(stored_prov, dict):
        stored_prov = {}

    stored_warnings = spill_row.get("warnings")
    if not isinstance(stored_warnings, list):
        stored_warnings = []
    warnings = [str(w) for w in stored_warnings]

    geo_status = (
        spill_row.get("geo_correction_status")
        or (satellite_image_row or {}).get("geo_correction_status")
        or stored_prov.get("geo_correction_status")
    )
    if geo_status == "legacy_transposed_geo":
        legacy_geo_warning = (
            "Legacy investigation record uses pre-Phase-5 transposed DARTIS coordinates; "
            "original coordinates and derived attribution/drift are preserved for traceability only "
            "and must not be treated as a verified investigation."
        )
        if legacy_geo_warning not in warnings:
            warnings.append(legacy_geo_warning)

    acq_dt = parse_timestamp((satellite_image_row or {}).get("acquired_at"))
    acq_verified = bool(
        (satellite_image_row or {}).get("acquisition_time_verified")
        if (satellite_image_row or {}).get("acquisition_time_verified") is not None
        else sat_meta.get("acquisition_time_verified", False)
    )
    if acq_dt is None:
        acq_verified = False

    processed_dt = (
        parse_timestamp(spill_row.get("processed_at"))
        or parse_timestamp(spill_row.get("detected_at"))
        or parse_timestamp(spill_row.get("created_at"))
        or datetime.now(timezone.utc)
    )
    est_release_dt = parse_timestamp(spill_row.get("estimated_origin_at"))

    if stored_mode_raw in (
        InvestigationMode.DEMO.value,
        InvestigationMode.HISTORICAL.value,
        InvestigationMode.LIVE.value,
    ):
        resolved_mode = InvestigationMode(stored_mode_raw)
        has_explicit_ref_col = "reference_time" in spill_row
        if has_explicit_ref_col:
            ref_dt = parse_timestamp(spill_row.get("reference_time"))
        else:
            ref_dt = est_release_dt or parse_timestamp(spill_row.get("detected_at"))

        ref_source = str(
            spill_row.get("reference_time_source")
            or ("unknown" if ref_dt is None else "stored_reference_time")
        )
        inv_id = str(
            stored_prov.get("investigation_id")
            or f"INV-{str(spill_row.get('spill_code') or spill_row.get('id'))}"
        )
        scenario_id = stored_prov.get("scenario_id")
        if not scenario_id and resolved_mode == InvestigationMode.DEMO:
            local_name = os.path.basename(str((satellite_image_row or {}).get("local_path") or ""))
            scenario_id = get_demo_scenario_id(local_name)

        return InvestigationContext(
            investigation_id=inv_id,
            investigation_mode=resolved_mode,
            reference_time=ref_dt,
            reference_time_source=ref_source,
            acquisition_time=acq_dt,
            acquisition_time_verified=acq_verified,
            processed_at=processed_dt,
            estimated_release_time=est_release_dt,
            ais_data_source=str(stored_prov.get("ais") or "unknown"),
            environment_data_source=str(stored_prov.get("environment") or "unknown"),
            metadata_source=str(
                stored_prov.get("sar")
                or (satellite_image_row or {}).get("metadata_source")
                or sat_meta.get("metadata_source")
                or "DARTIS"
            ),
            scenario_id=scenario_id,
            is_simulated=(resolved_mode == InvestigationMode.DEMO),
            warnings=warnings,
        )

    # Legacy pre-Phase-2 record reconstruction (explicitly labeled LEGACY, never LIVE)
    if est_release_dt is not None:
        legacy_ref = est_release_dt
        legacy_ref_source = "legacy_estimated_origin_at"
    elif spill_row.get("detected_at"):
        legacy_ref = parse_timestamp(spill_row.get("detected_at"))
        legacy_ref_source = "legacy_stored_detected_at"
    else:
        legacy_ref = None
        legacy_ref_source = "unknown"

    legacy_warning = (
        "Legacy investigation record created prior to Phase 2 provenance tracking; "
        "investigation mode and acquisition timestamp verification are unverified."
    )
    if legacy_warning not in warnings:
        warnings.append(legacy_warning)

    return InvestigationContext(
        investigation_id=f"LEGACY-{spill_row.get('spill_code') or spill_row.get('id')}",
        investigation_mode=InvestigationMode.LEGACY,
        reference_time=legacy_ref,
        reference_time_source=legacy_ref_source,
        acquisition_time=acq_dt,
        acquisition_time_verified=False,
        processed_at=processed_dt,
        estimated_release_time=est_release_dt,
        ais_data_source="legacy_unverified",
        environment_data_source="legacy_unverified",
        metadata_source=str(
            (satellite_image_row or {}).get("metadata_source")
            or sat_meta.get("metadata_source")
            or "legacy_database_record"
        ),
        scenario_id=None,
        is_simulated=False,
        warnings=warnings,
    )
