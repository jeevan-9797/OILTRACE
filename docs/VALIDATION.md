# Real-scene validation

Run the validation harness with a Sentinel-1 GRD scene, an AIS CSV, and a known or assumed source:

```text
python scripts/validate_real_scene.py --scene PATH_TO_GRD --ais PATH_TO_AIS_CSV --source LAT,LON
```

The harness reports whether the supplied source appears in the top three candidates. No real-scene result is reported until those inputs are supplied.

