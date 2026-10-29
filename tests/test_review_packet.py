import csv
import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("review_packet_cli", ROOT / "scripts/prepare_review_packet.py")
packet = importlib.util.module_from_spec(spec)
spec.loader.exec_module(packet)


def fixture(tmp_path):
    ids = [str(uuid4()), str(uuid4())]
    verified = []
    for run_id, strategy in zip(ids, ("baseline", "evidence_first"), strict=True):
        report = {"company_id": "SYNTHETIC-TEST", "question": "fixture-only", "as_of": "2026-01-01",
                  "finance": {"status": "passed"}, "strategy": strategy, "revision": 0,
                  "status": "needs_review", "synthetic": False, "model_usage": {"secret_marker": 900},
                  "harness": {"private_marker": 1}, "trace": [{"strategy_order": 1}],
                  "evidence": [{"quote": '</pre><script>alert("unsafe")</script>'}],
                  "assessment": {"observations": []}, "gaps": ["fixture gap"],
                  "request_hash": packet.digest({"strategy": strategy, "test_only": True})}
        (tmp_path / ("business-report-" + run_id + ".json")).write_text(json.dumps(report), encoding="utf-8")
        verified.append({"id": run_id, "strategy": strategy, "revision": 0,
                         "request_hash": report["request_hash"], "report_sha256": packet.digest(report)})
    path = tmp_path / "acceptance.json"
    path.write_text(json.dumps({"status": "passed_technical_checks_awaiting_human_review", "run_ids": ids,
                               "reports": verified}), encoding="utf-8")
    return path, ids


def test_packet_removes_mapping_and_usage_but_preserves_exact_evidence_and_empty_scores(tmp_path):
    path, ids = fixture(tmp_path)
    output = tmp_path / "packet"
    result = packet.prepare(path, output)
    assert result["ratings_submitted"] == result["approvals_submitted"] == result["network_calls"] == 0
    public = (output / "reviewer/reports.json").read_text(encoding="utf-8")
    assert all(value not in public for value in [*ids, "baseline", "evidence_first", "secret_marker", "private_marker", "strategy_order"])
    for item in json.loads(public):
        assert item["review_sha256"] == packet.digest(item["report"])
        assert item["report"]["gaps"] == ["fixture gap"]
        assert item["report"]["evidence"][0]["quote"].startswith('</pre><script>')
    page = (output / "reviewer/review.html").read_text(encoding="utf-8")
    assert '<script>' not in page and '&lt;script&gt;' in page
    with (output / "reviewer/human-review.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 2
    assert all(row["business_correctness_1to5"] == row["reviewer"] == row["decision"] == "" for row in rows)
    private = json.loads((output / "operator-key.json").read_text())
    assert {row["run_id"] for row in private["mapping"]} == set(ids)
    assert {row["strategy"] for row in private["mapping"]} == {"baseline", "evidence_first"}


def test_packet_refuses_overwrite_and_preserves_previous_review(tmp_path):
    path, _ = fixture(tmp_path)
    output = tmp_path / "packet"
    packet.prepare(path, output)
    before = (output / "operator-key.json").read_bytes()
    with pytest.raises(FileExistsError):
        packet.prepare(path, output)
    assert (output / "operator-key.json").read_bytes() == before


@pytest.mark.parametrize("mutation", ["different_finance", "already_approved", "duplicate_ids", "acceptance_failed"])
def test_packet_refuses_unmatched_or_unvalidated_reports_before_creating_output(tmp_path, mutation):
    path, ids = fixture(tmp_path)
    record = json.loads(path.read_text())
    if mutation == "duplicate_ids":
        record["run_ids"] = [ids[0], ids[0]]
    elif mutation == "acceptance_failed":
        record["status"] = "failed"
    else:
        report_path = tmp_path / ("business-report-" + ids[0] + ".json")
        report = json.loads(report_path.read_text())
        if mutation == "different_finance":
            report["finance"] = {"status": "different"}
        else:
            report["status"] = "completed"
        report_path.write_text(json.dumps(report))
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError):
        packet.prepare(path, tmp_path / "packet")
    assert not (tmp_path / "packet").exists()


@pytest.mark.parametrize("bad", [[], None, {"status": "passed_technical_checks_awaiting_human_review", "run_ids": [1, 2]}])
def test_malformed_record_fails_without_raw_attribute_traceback(tmp_path, bad):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad))
    with pytest.raises(ValueError):
        packet.prepare(path, tmp_path / "packet")


def test_report_edit_after_technical_acceptance_cannot_borrow_old_pass(tmp_path):
    path, ids = fixture(tmp_path)
    report_path = tmp_path / ("business-report-" + ids[0] + ".json")
    report = json.loads(report_path.read_text())
    report["assessment"] = {"observations": [{"explanation": "changed after validation"}]}
    report_path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="snapshot_mismatch"):
        packet.prepare(path, tmp_path / "packet")
