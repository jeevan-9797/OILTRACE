"""Single source of truth for the attribution score weights."""

ATTRIBUTION_WEIGHTS = {
    "spatial": 0.25,
    "trajectory": 0.25,
    "temporal": 0.20,
    "environment": 0.20,
    "behaviour": 0.10,
}

assert sum(ATTRIBUTION_WEIGHTS.values()) == 1.0

