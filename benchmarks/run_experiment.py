"""Run an isolated benchmark and save its measured report as JSON."""

import argparse
import asyncio
import json
from pathlib import Path

from modelmesh.benchmarks import Experiment, measurements


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    values = json.loads(args.config.read_text(encoding="utf-8")) if args.config else {}
    result = asyncio.run(measurements(Experiment.model_validate(values)))
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    for item in result["results"]:
        print(json.dumps({key: value for key, value in item.items() if key != "raw"}))


if __name__ == "__main__":
    main()
