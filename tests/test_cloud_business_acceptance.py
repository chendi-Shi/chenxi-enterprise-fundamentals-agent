"""Adversarial checks for the deployment probe; no network or real company data."""
import copy
import importlib.util
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from fundamentals.finance import FinancialDataset, analyze_financials
from fundamentals.retrieval import SourceDocument, document_digest, retrieve

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/cloud_business_acceptance.py"
spec = importlib.util.spec_from_file_location("business_probe", SCRIPT)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


@pytest.fixture
def case():
    # Values are deliberately invented test-only fixtures, not live inputs.
    common = {"currency": "JPY", "scale": 1, "period_start": "2025-01-01", "period_end": "2025-12-31",
              "available_at": "2026-03-01", "basis": "annual", "scope": "consolidated",
              "source_id": "SYNTHETIC-FIXTURE", "source_locator": "synthetic test worksheet"}
    dataset = FinancialDataset(company_id="FIXTURE", company_name="Invented test fixture", reporting_currency="JPY",
                               synthetic=False, records=[{**common, "metric": "revenue", "value": "100"},
                                                         {**common, "metric": "gross_profit", "value": "20"}])
    finance = analyze_financials(dataset, date(2026, 4, 1))
    doc = SourceDocument(company_id="FIXTURE", title="Synthetic test source", available_at="2026-03-01",
                         text="This is synthetic test evidence about industry demand.", synthetic=False)
    payload = doc.model_dump(mode="json")
    resources = [{"id": "fixture-document", "tenant": "fixture", "payload": payload, "content_hash": document_digest(payload)}]
    evidence = retrieve(resources, "FIXTURE", date(2026, 4, 1), "industry demand", limit=3)
    report = {"status": "needs_review", "company_id": "FIXTURE", "as_of": "2026-04-01", "synthetic": False,
              "assessment_policy_version": probe.ASSESSMENT_POLICY_VERSION, "request_hash": "a" * 64, "finance": finance, "document_conflicts": [], "evidence": evidence,
              "assessment": {"status": "available", "observations": [{"citation_id": evidence[0]["chunk_id"],
                                                                        "quote": "synthetic test evidence"}]},
              "model_usage": {"attempt_count": 1, "status": "partial", "totals": None,
                              "by_component": [{"provider": "api.deepseek.com", "component": "assessor", "attempt_count": 1}],
                              "cost": {"status": "unavailable"}}}
    oracle = {"expected": [{"metric": "gross_margin", "period_end": "2025-12-31", "basis": "annual",
                             "expected_decimal_60sig": "0.2", "unit": "ratio"}],
              "expected_unavailable": [{"metric": m["metric"], "period_end": m["period_end"]}
                                       for m in finance["metrics"] if m["status"] == "unavailable"],
              "expected_anomalies": []}
    request = {"company_id": "FIXTURE", "as_of": "2026-04-01", "dataset": dataset.model_dump(mode="json")}
    return report, oracle, request, resources


def test_partial_usage_is_not_faked_as_zero_or_required_to_be_complete(case):
    assert probe.validate_report(*case) == []


@pytest.mark.parametrize("mutation,code", [
    (lambda r: r["finance"]["metrics"][0].update(value="0.21"), "oracle_mismatch"),
    (lambda r: r["finance"]["sources"][0].update(scope="unknown"), "financial_source_snapshot_mismatch"),
    (lambda r: r["assessment"]["observations"][0].update(quote="fabricated quotation"), "model_observation_unquoted_or_invalid"),
    (lambda r: r["evidence"][0].update(quote="changed source text"), "citation_source_gate_failed"),
    (lambda r: r["model_usage"].update(attempt_count=0), "no_recorded_real_model_attempt"),
    (lambda r: r["model_usage"]["by_component"][0].update(provider="other.invalid"), "no_deepseek_assessment_attempt"),
    (lambda r: r["finance"]["metrics"].append({"metric": "fabricated_profit", "period_end": "2025-12-31", "value": "1"}), "unexpected_or_missing_metric_output"),
    (lambda r: r.update(status="completed"), "report_not_unblocked_pending_review"),
])
def test_probe_rejects_untruthful_success(case, mutation, code):
    values = copy.deepcopy(case)
    mutation(values[0])
    assert any(error.startswith(code) for error in probe.validate_report(*values))


@pytest.mark.asyncio
async def test_execution_observes_pair_and_never_submits_approval_or_rating(case, tmp_path, monkeypatch):
    report, oracle, request, resources = case
    token_file = tmp_path / "synthetic-token.txt"
    token_file.write_text("synthetic-local-probe-token-" + "x" * 32, encoding="utf-8")
    paths = []
    reads = {"run-a": 0, "run-b": 0}

    def handler(http_request):
        path = http_request.url.path
        paths.append((http_request.method, path))
        if path == "/api/status":
            return httpx.Response(200, json={"environment": "production", "model_mode": "gateway", "allow_real_data": True,
                                            "data_policy": "approved_sanitized_only", "workflow_version": "fixture/4", "tenant": "fixture", "assessment_policy_version": probe.ASSESSMENT_POLICY_VERSION})
        if path == "/api/datasets/import":
            return httpx.Response(201, json={"id": "fixture-dataset"})
        if path == "/api/documents/import":
            return httpx.Response(201, json={"id": "fixture-document"})
        if path == "/api/experiments":
            return httpx.Response(201, json={"id": "fixture-study", "configuration": {"workflow_version": "fixture/4"}})
        if path == "/api/experiments/fixture-study/runs":
            return httpx.Response(202, json={"runs": [{"id": "run-a"}, {"id": "run-b"}]})
        if path in {"/api/runs/run-a", "/api/runs/run-b"}:
            identifier = path.rsplit("/", 1)[1]
            reads[identifier] += 1
            if reads[identifier] == 1:
                return httpx.Response(200, json={"id": identifier, "status": "running"})
            value = copy.deepcopy(report)
            value.update(strategy="baseline" if identifier == "run-a" else "evidence_first", revision=0)
            return httpx.Response(200, json={"id": identifier, "status": "waiting_review", "result": {"report": value}})
        if path == "/api/experiments/fixture-study":
            return httpx.Response(200, json={"stats": {"groups": {"baseline": {"samples": 1, "rated": 0},
                                                                                 "evidence_first": {"samples": 1, "rated": 0}}}})
        raise AssertionError("unexpected mutation or route: " + path)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(probe.httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(probe.asyncio, "sleep", no_wait)
    args = SimpleNamespace(token_file=token_file, base_url="https://fixture.invalid", output=tmp_path / "result.json", wait_seconds=60)
    inputs = {"financials.json": request["dataset"], "documents.json": [resources[0]["payload"]],
              "oracle.json": oracle, "request-template.json": {**request, "question": "synthetic fixture question"}}
    result = await probe.execute(args, inputs, {})
    assert result["status"] == "passed_technical_checks_awaiting_human_review"
    assert result["max_observed_running"] == 2 and result["observed_overlap"]
    assert not result["human_approval_submitted"] and not result["human_quality_rating_submitted"]
    assert not any("/review" in path or "/rating" in path or "/evaluation" in path for _, path in paths)
    assert "synthetic-local-probe-token" not in args.output.read_text(encoding="utf-8")
