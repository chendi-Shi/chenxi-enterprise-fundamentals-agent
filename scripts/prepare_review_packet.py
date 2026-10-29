"""Prepare a local, unscored paired review packet from saved acceptance evidence.

No network calls, credentials, approval or rating submissions. The reviewer
folder hides runtime/strategy/usage metadata; the operator key stays separate.
This reduces visible labels, but does not guarantee a knowledgeable owner is blind.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import re
import secrets
from pathlib import Path
from uuid import UUID

REVIEW_FIELDS = (
    "company_id", "company_name", "question", "as_of", "revision", "status", "synthetic",
    "finance", "evidence", "assessment", "gaps", "document_conflicts", "document_provenance",
    "conclusion", "recommendation", "confidence", "limitations", "reviewer_feedback",
)


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def load_json(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 8_000_000:
        raise ValueError("review_input_invalid")
    return json.loads(path.read_text(encoding="utf-8"))


def prepare(acceptance: Path, output: Path):
    record = load_json(acceptance)
    if not isinstance(record, dict) or record.get("status") != "passed_technical_checks_awaiting_human_review":
        raise ValueError("technical_acceptance_not_passed")
    ids = record.get("run_ids", [])
    if (not isinstance(ids, list) or len(ids) != 2 or any(not isinstance(value, str) for value in ids)
            or len(set(ids)) != 2 or any(str(UUID(value)) != value for value in ids)):
        raise ValueError("exactly_two_valid_distinct_run_ids_required")
    reports = [(run_id, load_json(acceptance.parent / ("business-report-" + run_id + ".json")))
               for run_id in ids]
    if any(not isinstance(report, dict) for _, report in reports):
        raise ValueError("report_object_required")
    verified = record.get("reports")
    if (not isinstance(verified, list) or len(verified) != 2
            or any(not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in verified)
            or {row["id"] for row in verified} != set(ids)):
        raise ValueError("verified_report_records_required")
    for run_id, report in reports:
        checked = next(row for row in verified if row["id"] == run_id)
        if (not isinstance(report.get("request_hash"), str)
                or re.fullmatch(r"[a-f0-9]{64}", report["request_hash"]) is None
                or checked.get("report_sha256") != digest(report)
                or any(checked.get(key) != report.get(key) for key in ("revision", "strategy", "request_hash"))):
            raise ValueError("verified_report_snapshot_mismatch")
    if {report.get("strategy") for _, report in reports} != {"baseline", "evidence_first"}:
        raise ValueError("two_strategies_required")
    for field in ("company_id", "question", "as_of", "finance"):
        if not reports[0][1].get(field) or reports[0][1].get(field) != reports[1][1].get(field):
            raise ValueError("paired_inputs_or_financial_output_mismatch")
    if any(report.get("status") != "needs_review" or report.get("synthetic") is not False
           or type(report.get("revision")) is not int or not 0 <= report["revision"] <= 2
           for _, report in reports) or reports[0][1]["revision"] != reports[1][1]["revision"]:
        raise ValueError("real_unapproved_reports_required")
    # Refuse reuse; previous evidence, mappings and human answers stay intact.
    output.mkdir(parents=False, exist_ok=False, mode=0o700)
    reviewer = output / "reviewer"
    reviewer.mkdir(mode=0o700)
    if secrets.randbelow(2):
        reports.reverse()
    public, private, rows = [], [], []
    for label, (run_id, report) in zip(("X", "Y"), reports, strict=True):
        sanitized = {key: report[key] for key in REVIEW_FIELDS if key in report}
        item = {"label": label, "report": sanitized, "review_sha256": digest(sanitized)}
        public.append(item)
        private.append({"label": label, "run_id": run_id, "strategy": report["strategy"],
                        "revision": report["revision"], "original_report_sha256": digest(report),
                        "review_sha256": item["review_sha256"]})
        rows.append({"label": label, "revision": report["revision"],
                     "review_sha256": item["review_sha256"], "reviewer": "", "reviewed_at": "",
                     "business_correctness_1to5": "", "citation_faithfulness_1to5": "",
                     "usefulness_1to5": "", "known_strategy_before_review": "",
                     "rationale_and_unresolved_gaps": "", "decision": ""})
    (reviewer / "reports.json").write_text(json.dumps(public, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (reviewer / "human-review.csv").open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    private_record = {"schema_version": "local-review-packet-v1", "experiment_id": record.get("experiment_id"),
                      "input_sha256": record.get("input_sha256"), "mapping": private,
                      "human_ratings_submitted": False, "approvals_submitted": False}
    (output / "operator-key.json").write_text(json.dumps(private_record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sections = []
    for item in public:
        report = item["report"]
        parts = [f'<section><h2>样本 {item["label"]}</h2>',
                 f'<p>报告版本 {report["revision"]} · 真实授权资料 · 待人工审校</p>',
                 '<p>' + html.escape(report.get("conclusion", "")) + '</p>']
        for key, title in (("finance", "财务计算与来源"), ("assessment", "模型暂定解读"),
                           ("evidence", "授权来源选段"), ("gaps", "缺口"),
                           ("document_conflicts", "来源冲突"), ("limitations", "限制")):
            parts.append('<h3>' + title + '</h3><pre>' + html.escape(
                json.dumps(report.get(key), ensure_ascii=False, indent=2)) + '</pre>')
        parts.append('<p class="hash">审阅副本摘要：' + item["review_sha256"] + '</p></section>')
        sections.append(''.join(parts))
    page = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>晨曦研究 · 待人工验收</title><style>body{font:16px/1.65 system-ui;margin:32px auto;max-width:1440px;padding:0 24px;color:#20352d;background:#f4f5f0}header,section{background:white;border:1px solid #d8ded7;border-radius:8px;padding:24px;margin-bottom:20px}.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f7f8f4;padding:16px;font:13px/1.65 ui-monospace,monospace}.hash{font-size:11px;overflow-wrap:anywhere}h1{font-size:28px}h2{color:#29624c}@media(max-width:900px){.grid{display:block}}</style>
<header><h1>两份报告，等待你的实际判断</h1><p>先独立阅读 X / Y，再填写同目录 human-review.csv。三项评分均为 1–5 分，需写明判断依据、缺口和是否事先知道策略。没有预填评分，也没有提交任何批准。</p>
<p>此副本隐藏结构化策略、执行顺序、用量和运行标识；研究正文或反馈仍可能透露策略，熟悉原报告的人也可能猜到分组。请保留这一限制。原始资料核验、解释是否忠实、现金流质量是否有足够证据，均需你本人判断。评分不会批准报告。</p>
<p>operator-key.json 由协调人保管，先完成独立评价再揭示。网页完全离线，不加载外部资源，也不会上传填写内容。最终服务端提交请使用本人账号及当前报告版本。</p></header><div class="grid">'''
    (reviewer / "review.html").write_text(page + ''.join(sections) + '</div></html>', encoding="utf-8")
    return {"status": "prepared_awaiting_real_reviewer", "reports": 2,
            "reviewer_page": str(reviewer / "review.html"), "network_calls": 0,
            "model_calls": 0, "ratings_submitted": 0, "approvals_submitted": 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--acceptance-output", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = prepare(args.acceptance_output, args.output_dir)
    except (ValueError, OSError, TypeError, KeyError) as error:
        print(json.dumps({"status": "failed", "error_type": type(error).__name__}))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
