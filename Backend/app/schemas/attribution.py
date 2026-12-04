from pydantic import BaseModel, Field
from typing import List


class VesselScore(BaseModel):

    mmsi: str

    vessel_name: str

    spatial_score: float

    temporal_score: float

    trajectory_score: float

    behaviour_score: float

    environment_score: float

    final_score: float

    rank: int | None = None

    evidence: dict | None = None

    vessel_type: str | None = None

    flag: str | None = None


class AttributionResponse(BaseModel):

    spill_id: str

    candidates: List[VesselScore]

    investigation_mode: str | None = None

    reference_time: str | None = None

    reference_time_source: str | None = None

    ais_status: str | None = None

    data_provenance: dict | None = None

    warnings: List[str] = Field(default_factory=list)