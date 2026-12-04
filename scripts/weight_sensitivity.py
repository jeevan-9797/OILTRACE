"""Perturb attribution weights and re-rank the checked-in fixture candidates."""

import json
from pathlib import Path

from Backend.app.core.attribution_weights import ATTRIBUTION_WEIGHTS

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "Backend" / "scripts" / "phase3_live_response.json"
OUTPUT = ROOT / "results" / "weight_sensitivity.json"


def normalise(weights):
    total = sum(weights.values())
    return {key: value / total for key, value in weights.items()}


def main():
    data = json.loads(SOURCE.read_text(encoding="utf-8"))
    fixture = next(item for item in data["attribution"] if item.get("candidates"))
    candidates = fixture["candidates"]
    baseline = max(candidates, key=lambda candidate: candidate["final_score"])["vessel_name"]
    rows = []
    for factor_name in ATTRIBUTION_WEIGHTS:
        for direction in ("minus_5_percent", "plus_5_percent"):
            factor = 0.95 if direction == "minus_5_percent" else 1.05
            perturbed = dict(ATTRIBUTION_WEIGHTS)
            perturbed[factor_name] *= factor
            weights = normalise(perturbed)
            ranked = sorted(
                candidates,
                key=lambda candidate: sum(
                    candidate[f"{name}_score"] * weight
                    for name, weight in weights.items()
                ),
                reverse=True,
            )
            top = ranked[0]["vessel_name"]
            rows.append({
                "perturbed_factor": factor_name,
                "direction": direction,
                "weights": weights,
                "baseline_top_1": baseline,
                "perturbed_top_1": top,
                "top_1_unchanged": top == baseline,
            })
    result = {"fixture": fixture["spill_id"], "baseline_top_1": baseline, "runs": rows}
    OUTPUT.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    unchanged = sum(row["top_1_unchanged"] for row in rows)
    print(f"weight sensitivity: {unchanged}/{len(rows)} perturbations keep top-1={baseline}")


if __name__ == "__main__":
    main()

