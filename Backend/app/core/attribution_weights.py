"""Single source of truth for the attribution score weights."""

ATTRIBUTION_WEIGHTS = {
    "spatial": 0.25,
    "trajectory": 0.25,
    "temporal": 0.20,
    "environment": 0.20,
    "behaviour": 0.10,
}

assert sum(ATTRIBUTION_WEIGHTS.values()) == 1.0

# Internal subcomponent weights for calculate_environment_score (must sum to 1.0).
# Kept separate from ATTRIBUTION_WEIGHTS so environment_score stays normalized on 0-100.
ENVIRONMENT_COMPONENT_WEIGHTS = {
    "spatial": 0.70,
    "temporal": 0.30,
}

assert sum(ENVIRONMENT_COMPONENT_WEIGHTS.values()) == 1.0

