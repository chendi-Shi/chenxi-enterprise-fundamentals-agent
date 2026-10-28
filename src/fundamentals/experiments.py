"""Paired synthetic evaluations, without alternate execution privileges.

Fixture expectations are authored test assertions, not completed human review.
Both live arms use the same authenticated public API and immutable source data.
"""

from __future__ import annotations

import copy
import csv
import json
import statistics
import time
from datetime import date
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx
from langgraph.checkpoint.memory import InMemorySaver

from .finance import FinancialDataset
from .graph import ResearchRequest, build_graph
from .retrieval import SourceDocument, document_digest, validate_evidence
from .strategies import STRATEGIES, STRATEGY_VERSION
from .tools import Principal, ToolContext


class EvaluationError(RuntimeError):
    """Safe code only; never reflect response bodies or credentials."""


def load_fixtures(path: Path) -> list[dict[str, Any]]:
    bundle = json.loads(path.read_text(encoding="utf-8"))
    if bundle.get("schema_version") != STRATEGY_VERSION or not 1 <= len(bundle.get("cases", [])) <= 20:
        raise EvaluationError("unsupported_fixture_bundle")
    cases = bundle["cases"]
    if len({case["id"] for case in cases}) != len(cases):
        raise EvaluationError("duplicate_fixture_case")
    for case in cases:
        if not isinstance(case.get("gold", {}).get("blocked"), bool):
            raise EvaluationError("missing_fixture_gate_expectation")
        keys = [item["key"] for item in case["documents"]]
        if len(set(keys)) != len(keys) or len(keys) > 20:
            raise EvaluationError("invalid_fixture_documents")
    return cases


def prepare_case(case: dict[str, Any], dataset: dict[str, Any], namespace: str):
    """Distinct repetitions retain identical values/text, with new provenance.

    This intentionally creates new synthetic snapshots; it does not disable
    production de-duplication. Both strategies share this exact snapshot.
    """
    data = copy.deepcopy(dataset)
    if data.get("synthetic") is not True:
        raise EvaluationError("only_synthetic_evaluation_data_allowed")
    for record in data["records"]:
        record["source_id"] = f"{record['source_id']}:{namespace}"
    for change in case.get("financial_changes", []):
        matches = [
            r
            for r in data["records"]
            if r["metric"] == change["metric"] and r["period_end"] == change["period_end"]
        ]
        if len(matches) != 1:
            raise EvaluationError("ambiguous_fixture_financial_change")
        matches[0]["value"] = change["value"]
    data = FinancialDataset.model_validate(data).model_dump(mode="json")
    documents = []
    for item in case["documents"]:
        payload = {k: copy.deepcopy(v) for k, v in item.items() if k != "key"}
        payload.update(
            company_id=data["company_id"],
            synthetic=True,
            source_uri=f"internal://synthetic/paired/{namespace}/{item['key']}",
        )
        documents.append((item["key"], SourceDocument.model_validate(payload).model_dump(mode="json")))
    return data, documents


def local_snapshot(case, dataset, namespace):
    data, sources = prepare_case(case, dataset, namespace)
    ids = {key: str(uuid5(NAMESPACE_URL, f"{namespace}/{key}")) for key, _ in sources}
    resources = []
    for key, payload in sources:
        payload["supersedes"] = [ids[old] for old in payload["supersedes"]]
        resources.append({"id": ids[key], "payload": payload, "content_hash": document_digest(payload)})
    return {
        "company_id": data["company_id"],
        "question": case["question"],
        "as_of": case["as_of"],
        "dataset": data,
        "documents": resources,
    }, ids


def score_report(case, snapshot, ids, report, strategy):
    """Mechanical source/gate checks. Quote coverage is not factual truth."""
    evidence = report.get("evidence", [])
    if not isinstance(evidence, list):
        evidence = []
    try:
        citation_errors = validate_evidence(
            evidence, snapshot["documents"], snapshot["company_id"], date.fromisoformat(snapshot["as_of"])
        )
    except (ValueError, TypeError, KeyError):
        citation_errors = ["invalid_evidence_envelope"]
    gold = case["gold"]
    covered = sum(
        any(
            hit.get("doc_id") == ids[item["document"]] and item["text"] in hit.get("quote", "")
            for hit in evidence
        )
        for item in gold["quotes"]
    )
    expected_sources = {ids[item["document"]] for item in gold["quotes"]}
    observed_sources = {item.get("doc_id") for item in evidence}
    actual_codes = {item.get("code") for item in report.get("document_conflicts", [])}
    checks = {
        "strategy_contract": report.get("strategy") == strategy
        and report.get("strategy_version") == STRATEGY_VERSION,
        "report_present": bool(report) and report.get("company_id") == snapshot["company_id"],
        "expected_gate_outcome": (report.get("status") == "blocked") == gold["blocked"],
        "exact_snapshot_citations": not citation_errors,
        "forbidden_sources_absent": not any(
            ids[key] in observed_sources for key in gold["forbidden_documents"]
        ),
        "expected_document_conflicts": set(gold["conflict_codes"]) == actual_codes,
        "blocked_has_no_assessment_claims": not gold["blocked"]
        or not report.get("assessment", {}).get("observations"),
    }
    provenance = report.get("document_provenance", {})
    for expected, actual in (
        ("active_documents", "active_document_ids"),
        ("excluded_future_documents", "excluded_future_ids"),
    ):
        if expected in gold:
            checks[expected] = {ids[key] for key in gold[expected]} == set(provenance.get(actual, []))
    tools = report.get("tool_results", [])
    denied = {"permission_denied", "unknown_tool", "invalid_arguments"}
    rejected = any(item.get("status") in denied for item in tools) or any(
        item.get("step") == "plan_gate" for item in report.get("trace", [])
    )
    return {
        "automatic_checks": checks,
        "automatic_pass_rate": sum(checks.values()) / len(checks),
        "expected_quote_coverage": covered / len(gold["quotes"]) if gold["quotes"] else None,
        "expected_source_coverage": len(expected_sources & observed_sources) / len(expected_sources)
        if expected_sources
        else None,
        "expected_quote_count": len(gold["quotes"]),
        "covered_quote_count": covered,
        "boundary_rejected": rejected,
        "blocked": report.get("status") == "blocked",
        "assessment_status": report.get("assessment", {}).get("status", "unavailable"),
        "model_usage": {
            "status": "unavailable",
            "reason": (
                "Provider token usage is not exposed by the report; "
                "context budget estimates are not token usage."
            ),
        },
        "human_correctness": {
            "status": "unavailable",
            "reason": "Awaiting separately recorded human review.",
        },
    }


def aggregate(records):
    groups = {}
    for strategy in STRATEGIES:
        rows = [item for item in records if item["strategy"] == strategy]
        coverage = [
            row["scores"]["expected_quote_coverage"]
            for row in rows
            if row["scores"]["expected_quote_coverage"] is not None
        ]
        groups[strategy] = {
            "runs": len(rows),
            "mean_quote_coverage": statistics.mean(coverage) if coverage else None,
            "mean_automatic_pass_rate": statistics.mean(r["scores"]["automatic_pass_rate"] for r in rows)
            if rows
            else None,
            "blocked_rate": sum(r["scores"]["blocked"] for r in rows) / len(rows) if rows else None,
            "boundary_refusal_rate": sum(r["scores"]["boundary_rejected"] for r in rows) / len(rows)
            if rows
            else None,
            "mean_wall_seconds": statistics.mean(r["wall_seconds"] for r in rows) if rows else None,
            "model_usage": "unavailable",
            "human_correctness": "unavailable",
        }
    pairs = {}
    for row in records:
        pairs.setdefault(row["pair_id"], {})[row["strategy"]] = row
    comparisons = []
    for pair_id, arms in pairs.items():
        if set(arms) != set(STRATEGIES):
            comparisons.append({"pair_id": pair_id, "complete": False})
            continue
        a, b = arms["baseline"], arms["evidence_first"]
        ac, bc = a["scores"]["expected_quote_coverage"], b["scores"]["expected_quote_coverage"]
        comparisons.append(
            {
                "pair_id": pair_id,
                "complete": True,
                "finance_identical": bool(a["report"].get("finance"))
                and bool(b["report"].get("finance"))
                and a["finance_hash"] == b["finance_hash"],
                "coverage_delta_b_minus_a": bc - ac if ac is not None and bc is not None else None,
                "wall_seconds_delta_b_minus_a": b["wall_seconds"] - a["wall_seconds"],
            }
        )
    return {
        "strategies": groups,
        "pairs": comparisons,
        "interpretation": (
            "Small paired synthetic engineering evaluation; no user experiment, "
            "human scoring, significance or production superiority claim."
        ),
    }


def _record(case, snapshot, ids, strategy, pair_id, run_id, report, seconds, mode):
    return {
        "case_id": case["id"],
        "case_hash": document_digest(case),
        "pair_id": pair_id,
        "strategy": strategy,
        "strategy_version": STRATEGY_VERSION,
        "run_id": run_id,
        "mode": mode,
        "wall_seconds": round(seconds, 6),
        "finance_hash": document_digest(report.get("finance", {})),
        "scores": score_report(case, snapshot, ids, report, strategy),
        "report": report,
    }


async def run_offline(cases, dataset, *, repeats=2, batch="offline"):
    records = []
    for index, case in enumerate(cases):
        for repeat in range(repeats):
            pair = f"{batch}-{index}-{repeat}"
            snapshot, ids = local_snapshot(case, dataset, pair)
            order = STRATEGIES if (index + repeat) % 2 == 0 else tuple(reversed(STRATEGIES))
            for strategy in order:
                request = ResearchRequest.model_validate({**snapshot, "strategy": strategy}).model_dump(
                    mode="json"
                )
                started = time.perf_counter()
                graph = build_graph(
                    InMemorySaver(),
                    principal=Principal(
                        "synthetic-evaluator",
                        "synthetic-evaluation",
                        frozenset({"financials:read", "documents:read"}),
                    ),
                    context=ToolContext("synthetic-evaluation", f"{pair}-{strategy}", {"request": request}),
                )
                result = await graph.ainvoke(
                    {}, {"configurable": {"thread_id": f"{pair}-{strategy}"}, "recursion_limit": 100}
                )
                records.append(
                    _record(
                        case,
                        snapshot,
                        ids,
                        strategy,
                        pair,
                        f"{pair}-{strategy}",
                        result["report"],
                        time.perf_counter() - started,
                        "offline_rules_not_real_model",
                    )
                )
    return records


class PublicApiEvaluation:
    def __init__(self, client: httpx.Client, *, wait_seconds=900):
        self.client, self.wait_seconds = client, wait_seconds

    def request(self, method, path, payload=None, *, headers=None):
        try:
            response = self.client.request(method, "/api" + path, json=payload, headers=headers)
            if response.status_code not in {200, 201, 202}:
                raise EvaluationError(f"http_{response.status_code}_evaluation_stopped")
            value = response.json()
            if not isinstance(value, dict):
                raise EvaluationError("invalid_response_envelope")
            return value
        except httpx.HTTPError:
            raise EvaluationError("evaluation_network_request_failed") from None
        except ValueError:
            raise EvaluationError("invalid_response_json") from None

    @staticmethod
    def resource_id(value):
        try:
            return str(UUID(value["id"]))
        except (KeyError, ValueError, TypeError):
            raise EvaluationError("invalid_resource_identifier") from None

    def wait(self, run):
        deadline = time.monotonic() + self.wait_seconds
        identifier = self.resource_id(run)
        while True:
            if run.get("status") not in {"queued", "running"}:
                if run.get("status") not in {"waiting_review", "blocked"}:
                    raise EvaluationError("unexpected_run_terminal_state")
                report = (run.get("result") or {}).get("report")
                if not isinstance(report, dict):
                    raise EvaluationError("run_report_missing")
                return report
            if time.monotonic() >= deadline:
                raise EvaluationError("evaluation_wait_deadline")
            time.sleep(min(2, max(0, deadline - time.monotonic())))
            run = self.request("GET", f"/runs/{identifier}")

    def run(self, cases, dataset, *, repeats=2, batch=None, on_record=None):
        # CLI supplies a random batch already. Direct callers also need a new
        # namespace per invocation so an old completed run is never a new trial.
        if batch is None:
            batch = uuid4().hex[:12]
        status = self.request("GET", "/status")
        if status.get("model_mode") != "gateway" or status.get("allow_real_data") is not False:
            raise EvaluationError("requires_real_model_and_synthetic_only_policy")
        records = []
        observed_runs = set()
        for index, case in enumerate(cases):
            for repeat in range(repeats):
                pair = f"{batch}-{index}-{repeat}"
                data, sources = prepare_case(case, dataset, pair)
                dataset_id = self.resource_id(self.request("POST", "/datasets", data))
                ids, resources = {}, []
                for key, payload in sources:
                    try:
                        payload["supersedes"] = [ids[old] for old in payload["supersedes"]]
                    except KeyError:
                        raise EvaluationError("fixture_sources_must_be_in_version_order") from None
                    ids[key] = self.resource_id(self.request("POST", "/documents", payload))
                    resources.append(
                        {"id": ids[key], "payload": payload, "content_hash": document_digest(payload)}
                    )
                snapshot = {
                    "company_id": data["company_id"],
                    "dataset": data,
                    "documents": resources,
                    "question": case["question"],
                    "as_of": case["as_of"],
                }
                order = STRATEGIES if (index + repeat) % 2 == 0 else tuple(reversed(STRATEGIES))
                for strategy in order:
                    started = time.perf_counter()
                    row = self.request(
                        "POST",
                        "/runs",
                        {
                            "dataset_id": dataset_id,
                            "document_ids": list(ids.values()),
                            "question": case["question"],
                            "as_of": case["as_of"],
                            "strategy": strategy,
                        },
                        headers={"Idempotency-Key": f"{pair}-{strategy}"},
                    )
                    run_id = self.resource_id(row)
                    if run_id in observed_runs:
                        raise EvaluationError("deduplicated_run_cannot_count_as_new_trial")
                    # This API returns newly created work as queued. A reused
                    # batch may instead return an already-running/final result.
                    if row.get("status") != "queued":
                        raise EvaluationError("existing_run_cannot_count_as_new_trial")
                    observed_runs.add(run_id)
                    report = self.wait(row)
                    record = _record(
                        case,
                        snapshot,
                        ids,
                        strategy,
                        pair,
                        run_id,
                        report,
                        time.perf_counter() - started,
                        "live_authenticated_api",
                    )
                    records.append(record)
                    if on_record:
                        on_record(records)
        return records


def write_results(records, directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    summary = {"strategy_version": STRATEGY_VERSION, "aggregate": aggregate(records), "records": records}
    (directory / "results.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    blind, key = [], []
    for record in records:
        pair_hash = document_digest({"pair": record["pair_id"]})
        reversed_labels = int(pair_hash[0], 16) % 2
        label = ("X", "Y")[STRATEGIES.index(record["strategy"]) ^ reversed_labels]
        blind_id = f"{record['pair_id']}-{label}"
        report = copy.deepcopy(record["report"])
        for name in ("strategy", "strategy_version", "strategy_notes", "request_hash"):
            report.pop(name, None)
        report_hash = document_digest(report)
        blind.append(
            {"blind_id": blind_id, "case_id": record["case_id"], "report_hash": report_hash, "report": report}
        )
        key.append({"blind_id": blind_id, "strategy": record["strategy"], "report_hash": report_hash})
    (directory / "blind-reports.json").write_text(
        json.dumps(blind, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (directory / "operator-key.json").write_text(
        json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    # Preserve completed rows and append newly finished trials during export.
    review_path = directory / "human-review.csv"
    existing = {}
    if review_path.exists():
        with review_path.open(encoding="utf-8-sig", newline="") as stream:
            existing = {row["blind_id"]: row for row in csv.DictReader(stream)}
    with review_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=[
                "blind_id",
                "report_hash",
                "faithfulness",
                "causal_restraint",
                "completeness",
                "reviewer",
                "reviewed_at",
                "notes",
            ],
        )
        writer.writeheader()
        for item in blind:
            row = existing.get(
                item["blind_id"], {"blind_id": item["blind_id"], "report_hash": item["report_hash"]}
            )
            if row["report_hash"] != item["report_hash"]:
                raise EvaluationError("cannot_replace_previously_exported_human_review")
            writer.writerow(row)
    return summary


def score_human_reviews(directory: Path):
    """Require explicit, signed binary judgments bound to each exported report."""
    keys = {
        item["blind_id"]: item
        for item in json.loads((directory / "operator-key.json").read_text(encoding="utf-8"))
    }
    reports = json.loads((directory / "blind-reports.json").read_text(encoding="utf-8"))
    if {item["blind_id"] for item in reports} != set(keys) or any(
        document_digest(item["report"]) != keys[item["blind_id"]]["report_hash"] for item in reports
    ):
        raise EvaluationError("human_review_report_changed")
    scores = {strategy: [] for strategy in STRATEGIES}
    seen = set()
    with (directory / "human-review.csv").open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            identifier = row["blind_id"]
            if (
                identifier in seen
                or identifier not in keys
                or row["report_hash"] != keys[identifier]["report_hash"]
            ):
                raise EvaluationError("human_review_reference_mismatch")
            seen.add(identifier)
            fields = [row[name] for name in ("faithfulness", "causal_restraint", "completeness")]
            if not any(fields) and not row["reviewer"] and not row["reviewed_at"]:
                continue
            if (
                any(value not in {"0", "1"} for value in fields)
                or not row["reviewer"].strip()
                or not row["reviewed_at"].strip()
            ):
                raise EvaluationError("human_review_requires_complete_signed_scores")
            scores[keys[identifier]["strategy"]].append(sum(int(v) for v in fields) / len(fields))
    return {
        strategy: {
            "status": "available" if values else "unavailable",
            "reviewed_reports": len(values),
            "mean_three_criterion_score": statistics.mean(values) if values else None,
        }
        for strategy, values in scores.items()
    }
