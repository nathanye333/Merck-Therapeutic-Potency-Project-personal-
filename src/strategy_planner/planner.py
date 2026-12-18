"""Strategy Planner: NRP call, parse, repair, rules fallback, LangGraph node."""

from __future__ import annotations

import json
import re
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Protocol, TypedDict

from pydantic import ValidationError

from molecular_designer.designer import call_nrp_json, load_nrp_client
from strategy_planner.rules import rules_planner
from strategy_planner.schemas import PlannerRequest, PlannerResponse
from strategy_planner.validate import validate_planner_response

# ---------------------------------------------------------------------------
# NRP defaults (same stack as Designer; tune here for the Planner only)
# ---------------------------------------------------------------------------

NRP_BASE_URL = "https://ellm.nrp-nautilus.io/v1"
DEFAULT_MODEL = "qwen3"
# Faster model for attempt-2 repair / transport retry (avoids rules_fallback on timeouts).
REPAIR_MODEL = "qwen3-small"
DEFAULT_TEMPERATURE = 0.3  # planning is more deterministic than molecule generation
DEFAULT_REASONING_EFFORT = "medium"  # qwen3 defaults to xhigh; low cuts latency
DEFAULT_ENABLE_THINKING = True
DEFAULT_MAX_ATTEMPTS = 2

# Match Designer transport retries: timeouts / connection blips must not kill a run.
_RETRIABLE_HTTP = frozenset({429, 500, 502, 503, 504})
_RETRIABLE_ERROR_TYPES = frozenset({
    "InternalServerError", "APIConnectionError", "RateLimitError", "APITimeoutError",
    "TimeoutError",
})


class ChatClient(Protocol):
    class chat:  # noqa: N801
        class completions:
            @staticmethod
            def create(**kwargs: Any) -> Any: ...


@dataclass
class ParseResult:
    response: PlannerResponse | None
    raw_text: str
    reasons: list[str]

    @property
    def ok(self) -> bool:
        return self.response is not None and not self.reasons


def _exception_is_retriable(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status in _RETRIABLE_HTTP:
        return True
    name = type(exc).__name__
    if name in _RETRIABLE_ERROR_TYPES:
        return True
    # Controllers may wrap transport errors as RuntimeError("... (APITimeoutError); ...").
    if isinstance(exc, RuntimeError):
        message = str(exc)
        return any(token in message for token in _RETRIABLE_ERROR_TYPES)
    return False


def extract_json_object(text: str) -> str:
    if not text:
        raise ValueError("empty LLM response")
    raw = text.strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
    raw = re.sub(r"\s*```$", "", raw)
    raw = raw.strip()
    if raw.startswith("{") and raw.endswith("}"):
        return raw
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("no JSON object found in LLM response")
    return raw[start : end + 1]


def parse_planner_response(text: str, request: PlannerRequest) -> ParseResult:
    try:
        payload = json.loads(extract_json_object(text))
    except (ValueError, json.JSONDecodeError) as exc:
        return ParseResult(response=None, raw_text=text, reasons=[f"JSON parse failed: {exc}"])

    try:
        response = PlannerResponse.model_validate(payload)
    except ValidationError as exc:
        return ParseResult(
            response=None,
            raw_text=text,
            reasons=[f"schema parse failed: {exc}"],
        )

    reasons = validate_planner_response(response, request)
    return ParseResult(response=response if not reasons else None, raw_text=text, reasons=reasons)


def run_planner(
    request: PlannerRequest,
    *,
    client: ChatClient | None = None,
    model: str = DEFAULT_MODEL,
    temperature: float = DEFAULT_TEMPERATURE,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    enable_thinking: bool = DEFAULT_ENABLE_THINKING,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    use_llm: bool = True,
) -> PlannerResponse:
    """Plan the next round with deterministic rules; optional soft-knob LLM.

    Mix, parents, and niches always come from ``rules_planner``. When ``use_llm``
    is true, a small LLM may propose stance + clamped knob_deltas (stored on
    ``meta.soft_knob_proposal`` for the strategist). It never emits workers.

    Retriable NRP transport errors consume an attempt; on exhaustion the rules
    draft is returned unchanged.
    """
    if type(max_attempts) is not int or max_attempts not in {1, 2}:
        raise ValueError("max_attempts must be 1 or 2")

    draft = rules_planner(request)
    if not use_llm or draft.stop:
        return draft

    from strategy_planner.soft_llm import apply_soft_llm_overlay, build_soft_llm_messages

    llm = client or load_nrp_client()
    timeout_scope = nullcontext
    if getattr(llm, "owns_nrp_timeout", False) is True:
        from workflow_controller.nrp_llm_semaphore import delegate_next_nrp_timeout

        timeout_scope = delegate_next_nrp_timeout
    messages = build_soft_llm_messages(request, draft)
    last_reasons: list[str] = []
    last_model = model

    for attempt in range(1, max_attempts + 1):
        if attempt == 1:
            attempt_model = model
            attempt_thinking = bool(enable_thinking)
            attempt_effort = reasoning_effort if attempt_thinking else "low"
        else:
            attempt_model = REPAIR_MODEL
            attempt_thinking = False
            attempt_effort = "low"
        last_model = attempt_model
        try:
            with timeout_scope():
                call = call_nrp_json(
                    llm,
                    model=attempt_model,
                    messages=messages,
                    temperature=temperature,
                    reasoning_effort=attempt_effort,
                    enable_thinking=attempt_thinking,
                )
        except Exception as exc:
            if not _exception_is_retriable(exc):
                raise
            last_reasons = [f"NRP transport error: {type(exc).__name__}"]
            continue

        polished, reasons = apply_soft_llm_overlay(
            draft, call.text, request=request
        )
        if polished is not None and not reasons:
            meta = dict(polished.meta or {})
            meta.update({
                "source": "rules_llm_soft",
                "model": attempt_model,
                "attempts": attempt,
                "reasoning_effort": attempt_effort,
                "enable_thinking": attempt_thinking,
            })
            return polished.model_copy(update={"meta": meta})

        last_reasons = reasons or ["soft knob overlay failed"]
        if attempt < max_attempts:
            messages = messages + [
                {"role": "assistant", "content": call.text},
                {
                    "role": "user",
                    "content": (
                        f"Previous JSON failed: {'; '.join(last_reasons[:8])}. "
                        "Resend soft-knob JSON only: stance, focus_lineage_ids, "
                        "avoid_lineage_ids, knob_deltas, rationale_short."
                    ),
                },
            ]

    meta = dict(draft.meta or {})
    meta.update(
        {
            "source": "rules",
            "model": last_model,
            "attempts": max_attempts,
            "llm_soft_failure_reasons": last_reasons,
        }
    )
    return draft.model_copy(update={"meta": meta})


class PlannerNodeState(TypedDict, total=False):
    planner_request: PlannerRequest | dict[str, Any]
    planner_response: PlannerResponse | dict[str, Any]


def strategy_planner_node(
    state: PlannerNodeState,
    *,
    client: ChatClient | None = None,
    model: str = DEFAULT_MODEL,
    temperature: float = DEFAULT_TEMPERATURE,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    enable_thinking: bool = DEFAULT_ENABLE_THINKING,
    use_llm: bool = True,
) -> PlannerNodeState:
    raw = state["planner_request"]
    request = (
        raw if isinstance(raw, PlannerRequest) else PlannerRequest.model_validate(raw)
    )
    response = run_planner(
        request,
        client=client,
        model=model,
        temperature=temperature,
        reasoning_effort=reasoning_effort,
        enable_thinking=enable_thinking,
        use_llm=use_llm,
    )
    return {"planner_response": response}


def make_strategy_planner_node(
    *,
    client: ChatClient | None = None,
    model: str = DEFAULT_MODEL,
    temperature: float = DEFAULT_TEMPERATURE,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    enable_thinking: bool = DEFAULT_ENABLE_THINKING,
    use_llm: bool = True,
):
    def _node(state: PlannerNodeState) -> PlannerNodeState:
        return strategy_planner_node(
            state,
            client=client,
            model=model,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
            enable_thinking=enable_thinking,
            use_llm=use_llm,
        )

    return _node
