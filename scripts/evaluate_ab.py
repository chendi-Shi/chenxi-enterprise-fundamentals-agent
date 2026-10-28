"""Run paired synthetic evaluations through the public Java gateway.

Credentials stay in a local token file and are never printed or saved in results.
The offline switch tests code paths only and cannot claim a real model A/B.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from fundamentals.experiments import (
    EvaluationError,
    PublicApiEvaluation,
    load_fixtures,
    run_offline,
    score_human_reviews,
    write_results,
)

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument(
        "--score-reviews",
        type=Path,
        help="Score an existing manually completed review directory; makes no API requests",
    )
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--case", action="append", dest="case_ids")
    parser.add_argument("--wait-seconds", type=int, default=900)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.score_reviews:
        result = score_human_reviews(args.score_reviews)
        (args.score_reviews / "human-scores.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if not 1 <= args.repeats <= 10 or not 30 <= args.wait_seconds <= 1800:
        parser.error("repeats must be 1..10; wait-seconds must be 30..1800")
    cases = load_fixtures(ROOT / "fixtures" / "ab_cases.json")
    if args.case_ids:
        if set(args.case_ids) - {case["id"] for case in cases}:
            parser.error("unknown fixture case")
        cases = [case for case in cases if case["id"] in args.case_ids]
    dataset = json.loads((ROOT / "examples" / "financials.json").read_text(encoding="utf-8"))
    batch = uuid4().hex[:12]
    output = args.output or ROOT / "outputs" / "ab" / batch
    if (output / "results.json").exists():
        parser.error("output already contains a trial; choose a new directory to preserve results")
    if args.offline:
        records = asyncio.run(run_offline(cases, dataset, repeats=args.repeats, batch=batch))
    else:
        if not args.base_url or not args.token_file:
            parser.error("live evaluation requires --base-url and --token-file")
        parsed = urlsplit(args.base_url)
        if (
            (
                parsed.scheme != "https"
                and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"})
            )
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            parser.error("use an explicit HTTPS gateway origin, or HTTP loopback for local verification")
        token = args.token_file.read_text(encoding="utf-8-sig").strip()
        if not token or len(token) > 4096 or any(character.isspace() for character in token):
            raise EvaluationError("invalid_local_token_file")
        with httpx.Client(
            base_url=args.base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            records = PublicApiEvaluation(client, wait_seconds=args.wait_seconds).run(
                cases,
                dataset,
                repeats=args.repeats,
                batch=batch,
                on_record=lambda rows: write_results(rows, output),
            )
    summary = write_results(records, output)
    print(
        json.dumps(
            {
                "output": str(output.resolve()),
                "mode": "offline_rules_not_real_model" if args.offline else "live_authenticated_api",
                "aggregate": summary["aggregate"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except EvaluationError as error:
        print(f"Evaluation stopped: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, ValueError, KeyError, TypeError):
        print("Evaluation stopped: invalid local fixture, output or credential file", file=sys.stderr)
        raise SystemExit(1) from None
