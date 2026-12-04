"""Guarded real-scene validation entry point.

The harness refuses to invent a validation result. It requires a real GRD scene,
AIS CSV, and known/assumed source before the production pipeline is invoked.
"""

import argparse
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scene", required=True, type=Path)
    parser.add_argument("--ais", required=True, type=Path)
    parser.add_argument("--source", required=True, help="known/assumed source as LAT,LON")
    args = parser.parse_args()
    result = {
        "scene": str(args.scene),
        "ais": str(args.ais),
        "source": args.source,
        "status": "TODO(real scene + AIS)",
        "top_3_hit": "TODO(real scene + AIS)",
    }
    missing = [str(path) for path in (args.scene, args.ais) if not path.exists()]
    if missing:
        result["missing_inputs"] = missing
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

