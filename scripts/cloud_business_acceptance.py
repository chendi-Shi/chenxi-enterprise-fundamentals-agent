"""Run an explicitly approved selected-source case through personal paired research.

No approval or quality-rating API is called. The local oracle checks arithmetic,
source identity and actual model execution, not the truth of every interpretation.
Credentials are read only from a token file; no response body is printed on error.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from decimal import Decimal, localcontext
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from fundamentals.assessor import ASSESSMENT_POLICY_VERSION
from fundamentals.finance import FinancialDataset
from fundamentals.retrieval import SourceDocument, document_digest, validate_evidence


class AcceptanceFailure(Exception):
    pass


def load_case(directory):
    names = ("financials.json", "documents.json", "request-template.json", "oracle.json", "source-manifest.json")
    data = {name: json.loads((directory / name).read_text(encoding="utf-8")) for name in names}
    dataset = FinancialDataset.model_validate(data["financials.json"])
    documents = [SourceDocument.model_validate(item) for item in data["documents.json"]]
    request, oracle = data["request-template.json"], data["oracle.json"]
    if dataset.synthetic or not documents or any(d.synthetic or d.company_id != dataset.company_id for d in documents):
        raise AcceptanceFailure("expected_same_company_real_selected_sources")
    if request.get("dataset") != dataset.model_dump(mode="json") or request.get("dcf") is not None:
        raise AcceptanceFailure("request_dataset_or_unrequested_valuation_mismatch")
    if any(r.scope != "consolidated" or str(r.available_at) > request["as_of"] for r in dataset.records):
        raise AcceptanceFailure("scope_or_asof_input_gate")
    if not oracle.get("expected") or not oracle.get("expected_unavailable"):
        raise AcceptanceFailure("oracle_is_incomplete")
    return data, {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in names}


def validate_report(report, oracle, request, resources):
    from datetime import date
    errors = []
    finance = report.get("finance", {})
    if report.get("assessment_policy_version") != ASSESSMENT_POLICY_VERSION:
        errors.append("assessment_policy_version_mismatch")
    if report.get("status") != "needs_review" or finance.get("status") != "passed":
        errors.append("report_not_unblocked_pending_review")
    if report.get("company_id") != request["company_id"] or report.get("as_of") != request["as_of"]:
        errors.append("company_or_asof_mismatch")
    if report.get("synthetic") is not False or finance.get("synthetic") is not False:
        errors.append("real_source_label_mismatch")
    if finance.get("reporting_currency") != request["dataset"]["reporting_currency"]:
        errors.append("reporting_currency_mismatch")
    if finance.get("conflicts") or report.get("document_conflicts"):
        errors.append("unresolved_source_conflict")
    expected_inputs = FinancialDataset.model_validate(request["dataset"]).records
    expected_sources = {record.record_id: record.model_dump(mode="json") for record in expected_inputs}
    actual_sources = finance.get("sources", [])
    if len(actual_sources) != len(expected_sources) or {s.get("id") for s in actual_sources} != expected_sources.keys() or any(
        source.get("id") not in expected_sources
        or any(source.get(k) != v for k, v in expected_sources.get(source.get("id"), {}).items())
        for source in actual_sources
    ):
        errors.append("financial_source_snapshot_mismatch")
    metrics = {(m.get("metric"), m.get("period_end")): m for m in finance.get("metrics", [])}
    if len(metrics) != len(finance.get("metrics", [])):
        errors.append("duplicate_metric_output")
    expected_keys = {(m["metric"], m["period_end"]) for m in [*oracle["expected"], *oracle["expected_unavailable"]]}
    if metrics.keys() != expected_keys:
        errors.append("unexpected_or_missing_metric_output")
    with localcontext() as ctx:
        ctx.prec = 80
        for expected in oracle["expected"]:
            actual = metrics.get((expected["metric"], expected["period_end"]), {})
            try:
                error = abs(Decimal(actual["value"]) - Decimal(expected["expected_decimal_60sig"]))
                good = actual.get("status") == "available" and error <= Decimal("1e-38")
                good = good and actual.get("basis") == expected["basis"]
                expected_unit = "currency" if expected["unit"] == "JPY" else "ratio"
                good = good and actual.get("unit") == expected_unit
                if expected_unit == "currency":
                    good = good and actual.get("currency") == "JPY"
                good = good and bool(actual.get("input_refs")) and set(actual["input_refs"]) <= expected_sources.keys()
            except (KeyError, TypeError, ValueError, ArithmeticError):
                good = False
            if not good:
                errors.append("oracle_mismatch:" + expected["metric"] + ":" + expected["period_end"])
    for expected in oracle["expected_unavailable"]:
        actual = metrics.get((expected["metric"], expected["period_end"]), {})
        if actual.get("status") != "unavailable" or actual.get("value") is not None:
            errors.append("missing_field_not_explicit:" + expected["metric"])
    if finance.get("valuation", {}).get("status") != "unavailable":
        errors.append("unrequested_valuation_present")
    if sorted(a.get("signal", "") for a in finance.get("anomalies", [])) != sorted(oracle["expected_anomalies"]):
        errors.append("unexpected_anomaly_results")
    evidence = report.get("evidence", [])
    if not evidence or validate_evidence(evidence, resources, request["company_id"], date.fromisoformat(request["as_of"])):
        errors.append("citation_source_gate_failed")
    assessment = report.get("assessment", {})
    if assessment.get("status") != "available" or not assessment.get("observations"):
        errors.append("real_model_assessment_not_available")
    else:
        citations = {item["chunk_id"]: item for item in evidence}
        for observation in assessment["observations"]:
            citation = citations.get(observation.get("citation_id"))
            if citation is None or observation.get("quote", "") not in citation["quote"] or len(observation.get("quote", "")) < 8:
                errors.append("model_observation_unquoted_or_invalid")
    usage = report.get("model_usage", {})
    if type(usage.get("attempt_count")) is not int or usage["attempt_count"] < 1:
        errors.append("no_recorded_real_model_attempt")
    components = usage.get("by_component", [])
    if not any(row.get("provider") == "api.deepseek.com" and row.get("component") == "assessor" and row.get("attempt_count", 0) >= 1 for row in components):
        errors.append("no_deepseek_assessment_attempt")
    if usage.get("cost", {}).get("status") != "unavailable":
        errors.append("unexpected_estimated_cost")
    return errors


async def execute(args, case, hashes):
    token = args.token_file.read_text(encoding="utf-8-sig").strip()
    if not 32 <= len(token) <= 512 or any(c.isspace() for c in token):
        raise AcceptanceFailure("invalid_token_file")
    result = {"status": "running", "input_sha256": hashes, "checks": [], "run_ids": [],
              "human_approval_submitted": False, "human_quality_rating_submitted": False,
              "business_quality_acceptance": "pending_human_review", "experiment_id": None,
              "max_observed_running": 0, "observed_overlap": False, "poll_rounds": [],
              "overlap_evidence_limit": "Two fresh GET responses per poll round, not an atomic DB snapshot or CPU-capacity measurement"}
    args.output.parent.mkdir(parents=True, exist_ok=True)

    def save():
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def check(ok, name):
        result["checks"].append({"name": name, "passed": bool(ok)})
        save()
        if not ok:
            raise AcceptanceFailure(name)

    async with httpx.AsyncClient(base_url=args.base_url, timeout=30, trust_env=False, follow_redirects=False,
                                 headers={"Authorization": "Bearer " + token}) as client:
        async def api(method, path, expected, payload=None, headers=None):
            response = await client.request(method, path, json=payload, headers=headers)
            if response.status_code != expected:
                result["http_failure"] = {"method": method, "path": path, "expected": expected, "actual": response.status_code}
                raise AcceptanceFailure("unexpected_http_status")
            return response.json()

        try:
            status = await api("GET", "/api/status", 200)
            check(status["environment"] == "production" and status["model_mode"] == "gateway", "production_gateway")
            check(status.get("assessment_policy_version") == ASSESSMENT_POLICY_VERSION, "current_assessment_policy")
            check(status.get("allow_real_data") is True and status.get("data_policy") == "approved_sanitized_only", "approved_selected_data_policy")
            result["workflow_version"] = status["workflow_version"]
            dataset = await api("POST", "/api/datasets/import", 201, {
                "filename": "financials.json", "content": json.dumps(case["financials.json"], ensure_ascii=False), "approved_sanitized": True})
            result["dataset_id"] = dataset["id"]
            save()
            resources = []
            for document in case["documents.json"]:
                saved = await api("POST", "/api/documents/import", 201, {"document": document, "approved_sanitized": True})
                resources.append({"id": saved["id"], "tenant": status["tenant"], "payload": document,
                                  "content_hash": document_digest(document)})
            result["document_ids"] = [item["id"] for item in resources]
            save()
            experiment = await api("POST", "/api/experiments", 201, {
                "name": "KIOXIA 官方历史财务真实验收 " + uuid4().hex[:8], "scope": "personal", "mode": "paired"})
            result["experiment_id"] = experiment["id"]
            check(experiment["configuration"]["workflow_version"] == status["workflow_version"], "current_workflow_paired_configuration")
            template = case["request-template.json"]
            payload = {"dataset_id": dataset["id"], "document_ids": result["document_ids"],
                       "question": template["question"], "as_of": template["as_of"], "dcf": None}
            key = uuid4().hex
            result["submission_key"] = key
            save()
            submitted = await api("POST", f"/api/experiments/{experiment['id']}/runs", 202, payload,
                                  {"Idempotency-Key": key})
            result["run_ids"] = [row["id"] for row in submitted["runs"]]
            check(len(set(result["run_ids"])) == 2, "two_distinct_paired_runs")
            deadline = asyncio.get_running_loop().time() + args.wait_seconds

            finished = {}
            while len(finished) < 2:
                if asyncio.get_running_loop().time() >= deadline:
                    raise AcceptanceFailure("bounded_poll_timeout")
                rows = await asyncio.gather(*(api("GET", "/api/runs/" + run_id, 200) for run_id in result["run_ids"]))
                statuses = {row["id"]: row["status"] for row in rows}
                running = sum(status == "running" for status in statuses.values())
                result["max_observed_running"] = max(result["max_observed_running"], running)
                result["observed_overlap"] = result["max_observed_running"] >= 2
                result["poll_rounds"].append({"round": len(result["poll_rounds"]) + 1, "statuses": statuses})
                for row in rows:
                    run_id = row["id"]
                    if row["status"] == "waiting_review" and run_id not in finished:
                        report = row["result"]["report"]
                        (args.output.parent / ("business-report-" + run_id + ".json")).write_text(
                            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        errors = validate_report(report, case["oracle.json"], template, resources)
                        if errors:
                            result.setdefault("report_validation_errors", {})[run_id] = errors
                        check(not errors, "report_oracle_sources_and_model:" + run_id)
                        finished[run_id] = {"id": run_id, "report_status": report["status"], "strategy": report["strategy"],
                                            "report_sha256": hashlib.sha256(json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest(),
                                            "request_hash": report["request_hash"],
                                            "revision": report["revision"], "metrics_available": report["finance"]["coverage"]["available_metrics"],
                                            "evidence_count": len(report["evidence"]), "model_usage": report["model_usage"]}
                    elif row["status"] not in {"queued", "running", "waiting_review"}:
                        raise AcceptanceFailure("unexpected_terminal_run_status")
                save()
                if len(finished) < 2:
                    await asyncio.sleep(5)
            result["reports"] = list(finished.values())
            check({r["strategy"] for r in result["reports"]} == {"baseline", "evidence_first"}, "same_snapshot_two_strategies")
            detail = await api("GET", f"/api/experiments/{experiment['id']}", 200)
            result["statistics"] = detail["stats"]
            check(sum(group["samples"] for group in detail["stats"]["groups"].values()) == 2, "statistics_two_samples")
            check(sum(group["rated"] for group in detail["stats"]["groups"].values()) == 0, "no_human_ratings_fabricated")
            check(sum(group.get("evaluated", 0) for group in detail["stats"]["groups"].values()) == 0, "no_human_evaluations_fabricated")
            result["status"] = "passed_technical_checks_awaiting_human_review"
        except Exception as exc:
            result["status"] = "failed"
            result["error"] = str(exc) if isinstance(exc, AcceptanceFailure) else type(exc).__name__
        finally:
            save()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case-dir", type=Path, required=True)
    parser.add_argument("--base-url")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--wait-seconds", type=int, default=900)
    parser.add_argument("--execute-approved-selected-case", action="store_true")
    args = parser.parse_args()
    case, hashes = load_case(args.case_dir)
    if not args.execute_approved_selected_case:
        print(json.dumps({"status": "local_input_validated_only", "files": len(hashes), "network_calls": 0}))
        return 0
    if not args.base_url or args.token_file is None or args.output is None:
        parser.error("Execution requires explicit HTTPS origin, token file and output path")
    origin = urlsplit(args.base_url)
    if origin.scheme != "https" or not origin.hostname or origin.username or origin.password or origin.query or origin.fragment or origin.path not in {"", "/"}:
        parser.error("Use an explicit HTTPS origin without credentials, query or fragment")
    if not 60 <= args.wait_seconds <= 1800:
        parser.error("wait-seconds must be 60..1800")
    result = asyncio.run(execute(args, case, hashes))
    print(json.dumps({"status": result["status"], "checks": len(result["checks"]), "output": str(args.output), "error": result.get("error")}))
    return 1 if result["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
