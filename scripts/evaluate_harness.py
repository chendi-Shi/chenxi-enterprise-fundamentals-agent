"""Run deterministic, offline Harness acceptance checks; never uses credentials."""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from fundamentals.harness_eval import evaluate_harness


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("outputs")
        / ("harness-evaluation-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ") + ".json"),
    )
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output already exists; choose a new evidence file")
    result = asyncio.run(evaluate_harness())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, ensure_ascii=False, indent=2)
        output.write("\n")
    print(
        json.dumps(
            {
                "passed": result["passed"],
                "totals": result["totals"],
                "mode": result["mode"],
                "real_model_calls": 0,
                "output": str(args.output),
            },
            ensure_ascii=False,
        )
    )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
