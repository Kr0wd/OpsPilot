"""OpenAI-compatible chat-completions provider (NVIDIA NIM by default). Reuses AnthropicLLM's retries, budgets, stats and
validation; only the request shape and the response extraction differ. Structured output is forced with a function
tool, then validated again. Not yet run against the live endpoint."""

import json

from pydantic import BaseModel

from app.agent.anthropic import SYSTEM, AnthropicLLM
from app.agent.contract import LLMError


class OpenAICompatLLM(AnthropicLLM):
    URL = "https://integrate.api.nvidia.com/v1/chat/completions"

    def __repr__(self) -> str:  # never show the key
        return f"OpenAICompatLLM(model={self._model!r})"

    def _build(self, tool: str, task: str, model: type[BaseModel], payload: dict) -> tuple[dict, dict]:
        body = {
            "model": self._model,
            "max_tokens": self._max_out,
            "temperature": 0,
            "chat_template_kwargs": {"enable_thinking": False},  # reasoning tokens would eat max_tokens
            "tools": [{"type": "function", "function": {"name": tool, "description": task, "parameters": model.model_json_schema()}}],
            "tool_choice": {"type": "function", "function": {"name": tool}},
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": json.dumps({"task": task, **payload}, ensure_ascii=True)},
            ],
        }
        return body, {"Authorization": f"Bearer {self._key}"}

    def _extract(self, data: dict, tool: str) -> list:
        usage = data.get("usage") or {}
        self.stats.input_tokens += int(usage.get("prompt_tokens") or 0)
        self.stats.output_tokens += int(usage.get("completion_tokens") or 0)
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise LLMError("model output was cut off by the token limit", "truncated")
        calls = [c["function"] for c in choice["message"].get("tool_calls") or [] if c.get("function", {}).get("name") == tool]
        return [json.loads(f["arguments"]) for f in calls]  # bad JSON -> ValueError -> invalid_output
