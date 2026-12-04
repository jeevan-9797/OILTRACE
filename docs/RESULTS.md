# Results

## Weight sensitivity

Command: `python scripts/weight_sensitivity.py`

Output: `weight sensitivity: 10/10 perturbations keep top-1=VESSEL ALPHA`

This is the checked-in fixture response, not a real-scene validation result.

## Positive benchmark runtime

Source: `evaluation/benchmark_positive_results.json`.

- Runs: 3
- Total API times: 23.18 s, 23.06 s, 23.52 s
- HTTP status: 200 on all 3 runs
- Detections/spills: 6/6 on each run
- Range: 23.06–23.52 s

These are fixture benchmark measurements, not real-scene + AIS validation.
