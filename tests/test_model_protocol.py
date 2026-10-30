import json

import httpx
import pytest

from fundamentals.assessor import GatewayAssessor
from fundamentals.model_protocol import configured_model_key, structured_chat_payload
from fundamentals.planner import GatewayPlanner, PlannerError


def completion(content, *, finish="stop", **message_fields):
    return {"choices": [{"finish_reason": finish, "message": {"content": content, **message_fields}}]}


def test_deepseek_planner_uses_json_mode_and_keeps_local_semantic_retry():
    payloads = []

    def handler(request):
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        payloads.append(json.loads(request.content))
        choice = {"template": "risk", "topic": "STOP" if len(payloads) == 1 else "debt"}
        return httpx.Response(200, json=completion(json.dumps(choice)))

    planner = GatewayPlanner(
        "https://api.deepseek.com",
        "synthetic-test-key",
        "deepseek-flash",
        transport=httpx.MockTransport(handler),
    )
    assert planner.choose("偿债风险", "DEMO-AI", [], []).topic == "debt"
    assert len(payloads) == 2
    for payload in payloads:
        assert payload["response_format"] == {"type": "json_object"}
        assert payload["max_tokens"] == 256
        assert payload["thinking"] == {"type": "disabled"}
        assert "max_completion_tokens" not in payload and "reasoning_effort" not in payload
        instruction = payload["messages"][0]["content"]
        assert "JSON Schema:" in instruction and "Valid JSON example:" in instruction
        example = json.loads(instruction.split("Valid JSON example: ")[1])
        assert example["template"] == "risk" and example["topic"] in {"debt", "cashflow"}
    assert "previous_output_rejected" in payloads[1]["messages"][1]["content"]


def test_deepseek_assessor_still_checks_exact_quote_and_sanitizes_retry():
    payloads = []
    quotation = "管理层认为产品结构变化有助于盈利改善，但具体贡献仍需核实。"

    def handler(request):
        payloads.append(json.loads(request.content))
        quote = "模型伪造的敏感引用不能流入重试提示词。" if len(payloads) == 1 else quotation
        content = {
            "observations": [
                {
                    "kind": "management_claim",
                    "quote": quote,
                    "citation_id": "ref-A",
                    "counter_citation_id": None,
                    "explanation": "这是管理层提供的归因，仍需独立资料交叉核验。",
                }
            ],
            "question_answer": {"sections": [{"topic": "general", "observation_indices": [],
                                                "cannot_determine": ["open_question"],
                                                "needed_evidence": ["question_specific_evidence"]}]},
        }
        return httpx.Response(200, json=completion(json.dumps(content)))

    result = GatewayAssessor(
        "https://api.deepseek.com/v1",
        "synthetic-test-key",
        "deepseek-flash",
        transport=httpx.MockTransport(handler),
    ).assess([{"chunk_id": "ref-A", "quote": quotation}], "盈利变化的可能原因是什么？")
    assert result["status"] == "available"
    assert result["observations"][0]["quote"] == quotation
    assert result["observations"][0]["explanation"].startswith("模型暂定解读（未证实）：")
    assert payloads[0]["response_format"] == {"type": "json_object"}
    assert payloads[0]["max_tokens"] == 1500
    assert payloads[0]["thinking"] == {"type": "disabled"}
    assert '"observations":[]' in payloads[0]["messages"][0]["content"]
    assert "模型伪造的敏感引用" not in json.dumps(payloads[1], ensure_ascii=False)
    assert "quote_must_be_exact_substring" in payloads[1]["messages"][-1]["content"]


@pytest.mark.parametrize(
    "envelope",
    [
        {"choices": []},
        {"choices": [None]},
        {"choices": [{"message": None}]},
        completion(None),
        completion(""),
        completion("   "),
        completion("{"),
        completion("{}", finish="length"),
        completion("{}", finish=None),
        completion("{}", tool_calls=[{"id": "not-authorized"}]),
    ],
)
@pytest.mark.parametrize("component", ["planner", "assessor"])
def test_deepseek_incomplete_or_malformed_responses_never_succeed(envelope, component):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=envelope)

    options = {
        "base_url": "https://api.deepseek.com",
        "api_key": "synthetic-test-key",
        "model": "deepseek-flash",
        "transport": httpx.MockTransport(handler),
    }
    if component == "planner":
        with pytest.raises(PlannerError, match="two attempts"):
            GatewayPlanner(**options).choose("偿债风险", "DEMO-AI", [], [])
    else:
        result = GatewayAssessor(**options).assess(
            [{"chunk_id": "ref-A", "quote": "这是经过引用验证门禁的原始资料片段。"}], "研究问题"
        )
        assert result["status"] == "failed" and result["observations"] == []
    assert len(requests) == 2


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://models.internal/v1",
        "https://api.deepseek.com.example/v1",
        "https://api.deepseek.com@other.example/v1",
    ],
)
def test_non_deepseek_hosts_keep_strict_schema_protocol(endpoint):
    messages = [{"role": "system", "content": "Return JSON."}, {"role": "user", "content": "{}"}]
    schema = {"type": "object", "additionalProperties": False, "properties": {}}
    payload = structured_chat_payload(
        endpoint=endpoint,
        model="configured-model",
        messages=messages,
        schema=schema,
        schema_name="test",
        example={},
        max_tokens=256,
    )
    assert payload["response_format"]["type"] == "json_schema"
    assert payload["response_format"]["json_schema"]["strict"] is True
    assert payload["max_completion_tokens"] == 256
    assert "thinking" not in payload and "max_tokens" not in payload
    assert payload["messages"] == messages


def test_deepseek_key_alias_cannot_fall_back_to_openai_key():
    environment = {"OPENAI_API_KEY": "openai-test-only", "DEEPSEEK_API_KEY": "deepseek-test-only"}
    assert configured_model_key("https://api.deepseek.com", environment) == "deepseek-test-only"
    assert configured_model_key("https://api.deepseek.com/v1", {"OPENAI_API_KEY": "openai-test-only"}) == ""
    assert (
        configured_model_key(
            "https://api.deepseek.com", {**environment, "MODEL_API_KEY": "explicit-test-only"}
        )
        == "explicit-test-only"
    )
    assert configured_model_key("https://models.internal/v1", environment) == "openai-test-only"
