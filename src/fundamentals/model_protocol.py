"""Provider wire formats selected only by the operator's configured endpoint.

JSON mode is a transport capability, not proof of schema or factual accuracy.
Callers still enforce their local Pydantic and semantic/citation gates.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit


def is_deepseek_endpoint(base_url: str) -> bool:
    try:
        return urlsplit(base_url).hostname == "api.deepseek.com"
    except ValueError:
        raise ValueError("Invalid model endpoint") from None


def configured_model_key(base_url: str, environment: Mapping[str, str]) -> str:
    """Never route an OpenAI alias to the DeepSeek endpoint automatically."""
    explicit = environment.get("MODEL_API_KEY", "")
    if explicit:
        return explicit
    alias = "DEEPSEEK_API_KEY" if is_deepseek_endpoint(base_url) else "OPENAI_API_KEY"
    return environment.get(alias, "")


def structured_chat_payload(
    *,
    endpoint: str,
    model: str,
    messages: list[dict[str, str]],
    schema: dict[str, Any],
    schema_name: str,
    example: dict[str, Any],
    max_tokens: int,
    reasoning_none: bool = False,
) -> dict[str, Any]:
    copied_messages = [dict(message) for message in messages]
    payload: dict[str, Any] = {"model": model, "messages": copied_messages}
    if is_deepseek_endpoint(endpoint):
        if not copied_messages or copied_messages[0].get("role") != "system":
            raise ValueError("JSON mode requires a code-owned system instruction")
        copied_messages[0]["content"] += (
            "\nReturn exactly one JSON object, with no markdown or surrounding prose. "
            "The application validates the following JSON Schema locally; all its constraints apply. "
            "The example demonstrates valid JSON syntax, not a source of facts or a required answer."
            "\nJSON Schema: "
            + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
            + "\nValid JSON example: "
            + json.dumps(example, ensure_ascii=False, separators=(",", ":"))
        )
        payload.update(
            {
                "response_format": {"type": "json_object"},
                "max_tokens": max_tokens,
                "thinking": {"type": "disabled"},
            }
        )
    else:
        payload.update(
            {
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema_name,
                        "strict": True,
                        "schema": schema,
                    },
                },
                "max_completion_tokens": max_tokens,
            }
        )
        if reasoning_none or model.startswith("gpt-6"):
            payload["reasoning_effort"] = "none"
    return payload
