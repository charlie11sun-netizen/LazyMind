from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from openai import APIError, OpenAI

from .budget import BudgetLedger
from .config import EvalConfig


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0
    reasoning_content: str | None = None
    cached_tokens: int = 0
    reasoning_tokens: int = 0

    def to_assistant_message(self) -> dict[str, Any]:
        msg: dict[str, Any] = {'role': 'assistant', 'content': self.content or ''}
        if self.reasoning_content is not None:
            msg['reasoning_content'] = self.reasoning_content
        if self.tool_calls:
            msg['tool_calls'] = [
                {
                    'id': tc.id,
                    'type': 'function',
                    'function': {'name': tc.name, 'arguments': json.dumps(tc.arguments, ensure_ascii=False)},
                }
                for tc in self.tool_calls
            ]
        return msg


@dataclass
class RoleUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    latency_ms: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            'calls': self.calls,
            'prompt_tokens': self.prompt_tokens,
            'completion_tokens': self.completion_tokens,
            'cached_tokens': self.cached_tokens,
            'reasoning_tokens': self.reasoning_tokens,
            'total_tokens': self.total_tokens,
            'latency_ms': round(self.latency_ms, 2),
        }


class UsageTracker:
    def __init__(self) -> None:
        self.by_role: dict[str, RoleUsage] = {}
        self.events: list[dict[str, Any]] = []
        self.cost_usd = 0.0

    def record(self, role: str, resp: LLMResponse, phase: str = '') -> None:
        usage = self.by_role.setdefault(role, RoleUsage())
        usage.calls += 1
        usage.prompt_tokens += resp.prompt_tokens
        usage.completion_tokens += resp.completion_tokens
        usage.cached_tokens += resp.cached_tokens
        usage.reasoning_tokens += resp.reasoning_tokens
        usage.latency_ms += resp.latency_ms
        self.events.append(
            {
                'role': role,
                'phase': phase,
                'prompt_tokens': resp.prompt_tokens,
                'completion_tokens': resp.completion_tokens,
                'cached_tokens': resp.cached_tokens,
                'reasoning_tokens': resp.reasoning_tokens,
                'latency_ms': round(resp.latency_ms, 2),
            }
        )

    def summary(self) -> dict[str, Any]:
        total_prompt = sum(u.prompt_tokens for u in self.by_role.values())
        total_completion = sum(u.completion_tokens for u in self.by_role.values())
        total_cached = sum(u.cached_tokens for u in self.by_role.values())
        total_reasoning = sum(u.reasoning_tokens for u in self.by_role.values())
        total_calls = sum(u.calls for u in self.by_role.values())
        total_latency_ms = sum(u.latency_ms for u in self.by_role.values())
        return {
            'total_calls': total_calls,
            'cost_usd': self.cost_usd,
            'prompt_tokens': total_prompt,
            'completion_tokens': total_completion,
            'cached_tokens': total_cached,
            'reasoning_tokens': total_reasoning,
            'total_tokens': total_prompt + total_completion,
            'llm_latency_ms': round(total_latency_ms, 2),
            'by_role': {k: v.to_dict() for k, v in self.by_role.items()},
        }


class LLMClient:
    """Unified OpenAI-compatible chat completions client with role-level accounting."""

    def __init__(self, config: EvalConfig, usage: UsageTracker, ledger: BudgetLedger):
        self.config = config
        self.usage = usage
        self.ledger = ledger
        self.deadline = time.perf_counter() + config.max_run_wall_s
        self._client = OpenAI(api_key=config.api_key, base_url=config.base_url, max_retries=0)

    def close(self) -> None:
        self._client.close()

    def chat(
        self,
        *,
        role: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        phase: str = '',
        max_tokens: int | None = None,
    ) -> LLMResponse:
        remaining = self.deadline - time.perf_counter()
        if remaining <= 0:
            raise TimeoutError('Task wall-clock limit exceeded')

        max_output = max_tokens or self.config.max_tokens
        kwargs: dict[str, Any] = {
            'model': self.config.model,
            'messages': messages,
            self.config.token_limit_field: max_output,
        }
        if self.config.temperature is not None:
            kwargs['temperature'] = self.config.temperature
        if tools:
            kwargs.update(tools=tools, tool_choice='auto')

        # UTF-8 request size plus room for provider chat framing estimates input cost.
        estimated_input = len(json.dumps(kwargs, ensure_ascii=False).encode('utf-8')) + 256
        request_id = self.ledger.reserve(estimated_input, max_output)
        t0 = time.perf_counter()
        try:
            raw = self._client.chat.completions.create(**kwargs, timeout=min(self.config.timeout_s, remaining))
        except APIError as exc:
            status = getattr(exc, 'status_code', None)
            detail = f'HTTP {status}' if status else type(exc).__name__
            raise RuntimeError(f'Provider request failed ({detail}); estimated cost remains reserved') from None
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        usage_obj = raw.usage
        if usage_obj is None:
            raise RuntimeError('Provider omitted token usage; the estimated cost remains reserved')
        self.usage.cost_usd += self.ledger.settle(request_id, usage_obj.prompt_tokens, usage_obj.completion_tokens)
        finish_reason = raw.choices[0].finish_reason
        msg = raw.choices[0].message
        parsed_calls: list[ToolCall] = []
        for tc in msg.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or '{}')
            except json.JSONDecodeError:
                args = {'_raw': tc.function.arguments}
            parsed_calls.append(ToolCall(id=tc.id, name=tc.function.name, arguments=args))
        if not (msg.content or '').strip() and not parsed_calls:
            print(
                f'  [EMPTY_LLM_RESP] {role} finish_reason={finish_reason}',
                flush=True,
            )
        reasoning_content = getattr(msg, 'reasoning_content', None)
        if reasoning_content is None and hasattr(msg, 'model_extra') and isinstance(msg.model_extra, dict):
            reasoning_content = msg.model_extra.get('reasoning_content')
        cached_tokens = int(getattr(usage_obj, 'prompt_cache_hit_tokens', 0) or 0)
        prompt_details = getattr(usage_obj, 'prompt_tokens_details', None)
        if prompt_details is not None:
            if not cached_tokens:
                cached_tokens = int(getattr(prompt_details, 'cached_tokens', 0) or 0)
        comp_details = getattr(usage_obj, 'completion_tokens_details', None)
        reasoning_tokens = (
            int(getattr(comp_details, 'reasoning_tokens', 0) or 0) if comp_details is not None else 0
        )
        resp = LLMResponse(
            content=msg.content or '',
            tool_calls=parsed_calls,
            prompt_tokens=int(getattr(usage_obj, 'prompt_tokens', 0) or 0),
            completion_tokens=int(getattr(usage_obj, 'completion_tokens', 0) or 0),
            latency_ms=elapsed_ms,
            reasoning_content=reasoning_content,
            cached_tokens=cached_tokens,
            reasoning_tokens=reasoning_tokens,
        )
        self.usage.record(role, resp, phase=phase)
        return resp
