"""Exercise real experiment APIs with synthetic data and two existing identities.

Any rating submitted here is labelled automated API verification, never a human
quality judgment. Credentials stay in local token files. Does not change users.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]


class Failed(Exception):
    pass


class Probe:
    def __init__(self, base, owner, peer, output, wait_seconds):
        self.tokens = {"owner": owner.read_text(encoding="utf-8-sig").strip(), "peer": peer.read_text(encoding="utf-8-sig").strip()}
        self.http = httpx.Client(base_url=base, timeout=30, trust_env=False, follow_redirects=False)
        self.output = output
        self.wait_seconds = wait_seconds
        self.result = {"status": "running", "checks": [], "run_ids": [], "experiment_ids": [], "synthetic_only": True, "human_quality_evaluation": False}

    def check(self, ok, name):
        self.result["checks"].append({"name": name, "passed": bool(ok)})
        if not ok:
            raise Failed(name)

    def request(self, actor, method, path, status, payload=None):
        r = self.http.request(method, path, headers={"Authorization": "Bearer " + self.tokens[actor]}, json=payload)
        if r.status_code != status:
            self.result["http_failure"] = {"actor": actor, "method": method, "path": path, "expected": status, "actual": r.status_code}
            raise Failed("unexpected_http_status")
        return r.json()

    def wait(self, actor, run_id, status):
        deadline = time.monotonic() + self.wait_seconds
        while time.monotonic() < deadline:
            row = self.request(actor, "GET", "/api/runs/" + run_id, 200)
            if row["status"] == status:
                return row
            if row["status"] in {"failed", "rejected", "blocked"}:
                raise Failed("unexpected_terminal_run")
            time.sleep(1)
        raise Failed("worker_timeout")

    def run(self):
        a = self.request("owner", "GET", "/api/status", 200)
        b = self.request("peer", "GET", "/api/status", 200)
        self.check(a["subject"] != b["subject"] and a["tenant"] == b["tenant"], "independent_users_same_tenant")
        self.check(a["model_mode"] == "gateway" and a["environment"] == "production", "production_model_gateway")
        self.check(a.get("workflow_version") == "fundamentals-python/4", "new_workflow_deployed")
        dataset = json.loads((ROOT / "examples/financials.json").read_text(encoding="utf-8"))
        documents = json.loads((ROOT / "examples/docs.json").read_text(encoding="utf-8"))
        self.check(dataset["synthetic"] is True and all(d["synthetic"] is True for d in documents), "synthetic_inputs_only")
        batch = uuid4().hex[:12]
        for row in dataset["records"]:
            row["source_id"] += "-experiment-" + batch
        for index, document in enumerate(documents):
            document["source_uri"] = f"internal://synthetic/experiment/{batch}/{index}"
        resources = {}
        for actor in self.tokens:
            resources[actor] = {
                "dataset_id": self.request(actor, "POST", "/api/datasets", 201, dataset)["id"],
                "document_ids": [self.request(actor, "POST", "/api/documents", 201, doc)["id"] for doc in documents],
                "question": "核验利润率、现金流和债务风险，并保留相反证据与未核验事项。",
                "as_of": "2026-10-28",
            }
        before = self.request("owner", "GET", "/api/runs", 200)
        secret_probe = "sk-" + "z" * 32  # deliberately fake adversarial fixture
        rejected = self.request("owner", "POST", "/api/runs", 422, {**resources["owner"], "question": "Validate this accidental key " + secret_probe})
        self.check(secret_probe not in json.dumps(rejected), "recognized_credential_not_reflected")
        after = self.request("owner", "GET", "/api/runs", 200)
        self.check({r["id"] for r in before} == {r["id"] for r in after}, "credential_input_never_persisted_or_executed")

        paired = self.request("owner", "POST", "/api/experiments", 201, {"name": "合成接口验收：配对与测试评分 " + batch, "scope": "personal", "mode": "paired"})
        pid = paired["id"]
        self.result["experiment_ids"].append(pid)
        self.request("peer", "GET", "/api/experiments/" + pid, 404)
        self.check(True, "private_experiment_hidden_from_peer")
        path = f"/api/experiments/{pid}/runs"
        self.request("owner", "POST", path, 422, {**resources["owner"], "strategy": "evidence_first"})
        self.check(True, "caller_cannot_override_experiment_strategy")
        submitted = self.request("owner", "POST", path, 202, resources["owner"])
        ids = [r["id"] for r in submitted["runs"]]
        self.check(len(ids) == len(set(ids)) == 2, "paired_trial_has_two_distinct_runs")
        self.result["run_ids"].extend(ids)
        replay = self.request("owner", "POST", path, 202, resources["owner"])
        self.check({r["id"] for r in replay["runs"]} == set(ids), "trial_replay_does_not_add_samples")
        for run_id in ids:
            row = self.wait("owner", run_id, "waiting_review")
            report = row["result"]["report"]
            self.check(report["assessment"]["status"] == "available", "paired_real_model_assessment_" + run_id)
            usage = report.get("model_usage", {})
            self.check(usage.get("status") == "available" and usage.get("totals", {}).get("total_tokens", 0) > 0, "provider_reported_usage_" + run_id)
            self.request("peer", "GET", f"/api/experiments/{pid}/samples/{run_id}", 404)
            revision = report["revision"]
            self.request("owner", "POST", f"/api/runs/{run_id}/review", 202, {"decision": "approve", "expected_revision": revision, "feedback": "仅验证合成接口流程，不代表真实投研采纳。"})
            self.wait("owner", run_id, "completed")
            sample_path = f"/api/experiments/{pid}/samples/{run_id}"
            sample = self.request("owner", "GET", sample_path, 200)
            self.check("strategy" not in sample["report"], "sample_view_omits_explicit_strategy_" + run_id)
            rating = {"expected_revision": revision, "business_correctness": 3, "citation_faithfulness": 3, "usefulness": 3, "comment": "自动接口验收评分，非研究员真实评价；不得用于业务优越性结论。"}
            self.request("owner", "POST", sample_path + "/rating", 201, rating)
            self.request("owner", "POST", sample_path + "/rating", 201, rating)
            self.request("owner", "POST", sample_path + "/rating", 409, {**rating, "usefulness": 5})
            self.request("peer", "POST", sample_path + "/rating", 404, rating)
            self.check(True, "rating_owner_only_and_idempotent_" + run_id)
        stats = self.request("owner", "GET", f"/api/experiments/{pid}", 200)["stats"]
        self.check(sum(group["samples"] for group in stats["groups"].values()) == 2, "pair_aggregate_counts_only_two_samples")
        self.check(sum(group["rated"] for group in stats["groups"].values()) == 2, "rating_replay_not_double_counted")
        self.check(stats.get("data_basis") == "synthetic_only", "statistics_explicitly_synthetic")
        self.result["paired_statistics"] = stats

        self.request("peer", "POST", "/api/experiments", 403, {"name": "unauthorized tenant experiment", "scope": "tenant", "mode": "online"})
        online = self.request("owner", "POST", "/api/experiments", 201, {"name": "合成接口验收：跨用户在线分桶 " + batch, "scope": "tenant", "mode": "online"})
        oid = online["id"]
        self.result["experiment_ids"].append(oid)
        online_runs = {}
        for actor in self.tokens:
            result = self.request(actor, "POST", f"/api/experiments/{oid}/runs", 202, resources[actor])
            self.check(len(result["runs"]) == 1, actor + "_online_one_assigned_arm")
            run_id = result["runs"][0]["id"]
            online_runs[actor] = run_id
            self.result["run_ids"].append(run_id)
            row = self.wait(actor, run_id, "waiting_review")
            self.check(row["result"]["report"]["assessment"]["status"] == "available", actor + "_online_real_model")
            invalid = {**resources[actor], "experiment_id": oid, "strategy": "baseline"}
            self.request(actor, "POST", "/api/runs", 422, invalid)
            self.check(True, actor + "_ordinary_route_cannot_override_assignment")
        self.check(online_runs["owner"] != online_runs["peer"], "shared_experiment_never_shares_user_runs")
        for actor, other in [("owner", "peer"), ("peer", "owner")]:
            self.request(actor, "GET", "/api/runs/" + online_runs[other], 404)
            self.request(actor, "GET", f"/api/experiments/{oid}/samples/" + online_runs[other], 404)
            own = self.request(actor, "GET", f"/api/experiments/{oid}", 200)
            self.check(all(sample["run_id"] != online_runs[other] for sample in own["samples"]), actor + "_sample_listing_private")
            expected = "tenant_aggregate" if actor == "owner" else "own_samples"
            self.check(own["stats"]["visibility"] == expected, actor + "_statistics_scope")
            if actor == "owner":
                self.result["online_statistics_before_test_cleanup"] = own["stats"]
        for actor, run_id in online_runs.items():
            row = self.request(actor, "GET", "/api/runs/" + run_id, 200)
            revision = row["result"]["report"]["revision"]
            self.request(actor, "POST", f"/api/runs/{run_id}/review", 202, {
                "decision": "reject", "expected_revision": revision,
                "feedback": "仅结束自动合成接口测试；不是业务评价。",
            })
            self.wait(actor, run_id, "rejected")
        self.check(True, "online_synthetic_tests_closed_without_queue_occupancy")
        self.result["status"] = "passed"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--owner-token-file", type=Path, default=ROOT / ".runtime/render-client-token.txt")
    parser.add_argument("--peer-token-file", type=Path, default=ROOT / ".runtime/render-isolation-token.txt")
    parser.add_argument("--output", type=Path, default=ROOT / "outputs/cloud-experiment-smoke.json")
    parser.add_argument("--wait-seconds", type=int, default=600)
    args = parser.parse_args()
    from urllib.parse import urlsplit
    origin = urlsplit(args.base_url)
    if origin.scheme != "https" or not origin.hostname or origin.username or origin.password or origin.query or origin.fragment or origin.path not in {"", "/"}:
        parser.error("Use an explicit HTTPS origin without credentials, query or fragment")
    if not 30 <= args.wait_seconds <= 1800:
        parser.error("wait-seconds must be 30..1800")
    probe = Probe(args.base_url, args.owner_token_file, args.peer_token_file, args.output, args.wait_seconds)
    try:
        probe.run()
    except Failed as exc:
        probe.result["status"] = "failed"
        probe.result["error"] = str(exc)
    except Exception as exc:
        probe.result["status"] = "failed"
        probe.result["error"] = type(exc).__name__
    finally:
        probe.http.close()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(probe.result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"status": probe.result["status"], "checks": len(probe.result["checks"]), "error": probe.result.get("error"), "output": str(args.output)}))
    return 0 if probe.result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
