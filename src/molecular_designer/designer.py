"""Molecular Designer: NRP call, parse, repair loop, and LangGraph adapter."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, TypedDict

from openai import OpenAI
from chemistry_scoring.filters import BasicFilterConfig

from molecular_designer.chemistry import BatchValidationResult, validate_candidate_batch
from molecular_designer.prompts import build_designer_messages, build_repair_user_message
from molecular_designer.schemas import (
    Candidate,
    DesignerRequest,
    DesignerResponse,
    LLMCandidateBatch,
    ResponseMeta,
)

# ---------------------------------------------------------------------------
# NRP client
# ---------------------------------------------------------------------------

NRP_BASE_URL = "https://ellm.nrp-nautilus.io/v1"
DEFAULT_MODEL = "qwen3-small"
DEFAULT_TEMPERATURE = 0.8
DEFAULT_REASONING_EFFORT = "low"  # qwen3 defaults to xhigh; low cuts latency
DEFAULT_ENABLE_THINKING = False


class ChatClient(Protocol):
    """Minimal protocol so tests can inject a fake client."""

    class chat:  # noqa: N801 — mirrors openai.OpenAI.chat
        class completions:
            @staticmethod
            def create(**kwargs: Any) -> Any: ...


@dataclass
class LLMCallResult:
    text: str
    model: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


def load_nrp_client(env_path: Path | None = None, key_name: str = "NRP_LLM_API_KEY") -> OpenAI:
    from workflow_controller.generation import read_api_key
    return OpenAI(api_key=read_api_key(env_path, key_name=key_name), base_url=NRP_BASE_URL,
                  timeout=300, max_retries=0)


def call_nrp_json(
    client: ChatClient,
    model: str,
    messages: list[dict[str, str]],
    *,
    temperature: float = DEFAULT_TEMPERATURE,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    enable_thinking: bool = DEFAULT_ENABLE_THINKING,
) -> LLMCallResult:
    extra_body: dict[str, Any]
    if enable_thinking:
        # reasoning_effort: "low" | "medium" | "xhigh" (qwen3 default)
        extra_body = {"reasoning_effort": reasoning_effort}
    else:
        extra_body = {"chat_template_kwargs": {"enable_thinking": False}}
    from workflow_controller.nrp_llm_semaphore import run_with_nrp_llm_slot
    completion = run_with_nrp_llm_slot(
        lambda: client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            extra_body=extra_body,
        )
    )
    text = (completion.choices[0].message.content or "").strip()
    usage = getattr(completion, "usage", None)
    return LLMCallResult(
        text=text,
        model=model,
        prompt_tokens=getattr(usage, "prompt_tokens", None) if usage else None,
        completion_tokens=getattr(usage, "completion_tokens", None) if usage else None,
        total_tokens=getattr(usage, "total_tokens", None) if usage else None,
    )


# ---------------------------------------------------------------------------
# Parse LLM JSON
# ---------------------------------------------------------------------------


@dataclass
class ParseResult:
    validation: BatchValidationResult
    raw_text: str
    parse_error: str | None = None

    @property
    def ok(self) -> bool:
        return self.parse_error is None and self.validation.ok

    @property
    def reasons(self) -> list[str]:
        reasons: list[str] = []
        if self.parse_error:
            reasons.append(self.parse_error)
        reasons.extend(self.validation.reasons)
        return reasons


def extract_json_object(text: str) -> str:
    """Strip markdown fences and pull the outermost JSON object."""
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


def parse_designer_response(
    text: str,
    request: DesignerRequest,
    filter_config: BasicFilterConfig | None = None,
    *,
    require_exact_count: bool = True,
    retained: list[Candidate] | None = None,
) -> ParseResult:
    try:
        payload = json.loads(extract_json_object(text))
    except (ValueError, json.JSONDecodeError) as exc:
        empty = BatchValidationResult()
        empty.reasons.append(f"JSON parse failed: {exc}")
        return ParseResult(validation=empty, raw_text=text, parse_error=str(exc))

    try:
        batch = LLMCandidateBatch.model_validate(payload)
    except Exception as exc:
        empty = BatchValidationResult()
        empty.reasons.append(f"schema parse failed: {exc}")
        return ParseResult(validation=empty, raw_text=text, parse_error=str(exc))

    if batch.seed_id is not None and batch.seed_id != request.seed.seed_id:
        empty = BatchValidationResult()
        empty.reasons.append(
            f"seed_id mismatch: got {batch.seed_id!r}, expected {request.seed.seed_id!r}"
        )
        return ParseResult(validation=empty, raw_text=text, parse_error=empty.reasons[0])

    if batch.mode is not None and batch.mode != request.seed.mode:
        empty = BatchValidationResult()
        empty.reasons.append(
            f"mode mismatch: got {batch.mode!r}, expected {request.seed.mode!r}"
        )
        return ParseResult(validation=empty, raw_text=text, parse_error=empty.reasons[0])

    validation = validate_candidate_batch(
        batch.candidates,
        request,
        filter_config,
        require_exact_count=require_exact_count,
        retained=retained,
    )
    return ParseResult(validation=validation, raw_text=text)


# ---------------------------------------------------------------------------
# Core runner
# ---------------------------------------------------------------------------


class DesignerGenerationError(RuntimeError):
    """Raised when the Designer fails after the allowed repair attempt."""

    def __init__(self, message: str, *, reasons: list[str] | None = None, raw_text: str = ""):
        super().__init__(message)
        self.reasons = reasons or []
        self.raw_text = raw_text


def run_designer_for_seed(
    request: DesignerRequest,
    *,
    client: ChatClient | None = None,
    model: str = DEFAULT_MODEL,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    enable_thinking: bool = DEFAULT_ENABLE_THINKING,
    filter_config: BasicFilterConfig | None = None,
    max_attempts: int = 2,
    allow_partial: bool = False,
    record_validation: Callable[[int, ParseResult], None] | None = None,
) -> DesignerResponse:
    """Generate a validated candidate batch for one seed (at most one repair).

    When ``allow_partial`` is True and chemistry/schema validation still fails after
    the last attempt, return whatever chemically valid candidates were accepted
    plus structured warnings instead of raising. Keep validated candidates during
    repair and request replacements for the unfilled slots. Transport/refusal
    failures still raise via the client layer.
    """
    if type(max_attempts) is not int or max_attempts not in {1, 2}:
        raise ValueError("max_attempts must be 1 or 2")
    llm = client or load_nrp_client()
    messages = build_designer_messages(request)

    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    saw_usage = False
    last_raw = ""
    last_reasons: list[str] = []
    last_parsed: ParseResult | None = None
    last_good_parsed: ParseResult | None = None  # last attempt with parse_error is None

    for attempt in range(1, max_attempts + 1):
        call = call_nrp_json(
            llm,
            model=model,
            messages=messages,
            reasoning_effort=reasoning_effort,
            enable_thinking=enable_thinking,
        )
        last_raw = call.text
        prompt_tokens, completion_tokens, total_tokens, saw_usage = _accumulate_usage(
            call, prompt_tokens, completion_tokens, total_tokens, saw_usage
        )

        # On the final attempt with allow_partial, keep any valid molecules.
        require_exact = not (allow_partial and attempt == max_attempts)
        parsed = parse_designer_response(
            call.text,
            request,
            filter_config,
            require_exact_count=require_exact,
            retained=last_good_parsed.validation.accepted if last_good_parsed else None,
        )
        if record_validation is not None:
            record_validation(attempt, parsed)
        last_parsed = parsed
        if parsed.parse_error is None:
            last_good_parsed = parsed
        if parsed.ok or (
            allow_partial
            and attempt == max_attempts
            and parsed.parse_error is None
            and not any(
                r.startswith("seed_id mismatch") or r.startswith("mode mismatch")
                for r in parsed.reasons
            )
        ):
            warnings: list[str] = []
            if allow_partial and not parsed.ok:
                warnings = list(parsed.reasons) or [
                    f"partial batch: accepted {len(parsed.validation.accepted)}/"
                    f"{request.n_for_this_seed}"
                ]
            elif allow_partial and len(parsed.validation.accepted) < request.n_for_this_seed:
                warnings = [
                    f"partial batch: accepted {len(parsed.validation.accepted)}/"
                    f"{request.n_for_this_seed}"
                ]
            return _build_response(
                request=request,
                parsed=parsed,
                model=model,
                attempts=attempt,
                prompt_tokens=prompt_tokens if saw_usage else None,
                completion_tokens=completion_tokens if saw_usage else None,
                total_tokens=total_tokens if saw_usage else None,
                warnings=warnings,
            )

        last_reasons = parsed.reasons
        if attempt < max_attempts:
            messages = messages + [
                {"role": "assistant", "content": call.text},
                {
                    "role": "user",
                    "content": build_repair_user_message(
                        request, parsed.reasons,
                        retained_smiles=tuple(candidate.smiles for candidate in parsed.validation.accepted),
                    ),
                },
            ]

    # Prefer the last parseable attempt when the final reply is unusable JSON/schema.
    fallback = last_parsed
    if fallback is None or fallback.parse_error is not None:
        fallback = last_good_parsed
    if allow_partial and fallback is not None and fallback.parse_error is None:
        n_acc = len(fallback.validation.accepted)
        if last_parsed is not None and last_parsed.parse_error is not None and last_parsed is not fallback:
            warnings = [
                f"repair unusable ({last_parsed.parse_error}); "
                f"kept prior attempt ({n_acc}/{request.n_for_this_seed} accepted)"
            ]
            warnings.extend(fallback.reasons)
        else:
            warnings = list(last_reasons) or [
                f"partial batch: accepted {n_acc}/{request.n_for_this_seed}"
            ]
        return _build_response(
            request=request,
            parsed=fallback,
            model=model,
            attempts=max_attempts,
            prompt_tokens=prompt_tokens if saw_usage else None,
            completion_tokens=completion_tokens if saw_usage else None,
            total_tokens=total_tokens if saw_usage else None,
            warnings=warnings,
        )

    raise DesignerGenerationError(
        f"Designer failed after {max_attempts} attempts for seed {request.seed.seed_id!r}: "
        f"{'; '.join(last_reasons)}",
        reasons=last_reasons,
        raw_text=last_raw,
    )


def _accumulate_usage(
    call: LLMCallResult,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    saw_usage: bool,
) -> tuple[int, int, int, bool]:
    if call.prompt_tokens is not None:
        prompt_tokens += call.prompt_tokens
        saw_usage = True
    if call.completion_tokens is not None:
        completion_tokens += call.completion_tokens
        saw_usage = True
    if call.total_tokens is not None:
        total_tokens += call.total_tokens
        saw_usage = True
    return prompt_tokens, completion_tokens, total_tokens, saw_usage


def _build_response(
    *,
    request: DesignerRequest,
    parsed: ParseResult,
    model: str,
    attempts: int,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    total_tokens: int | None,
    warnings: list[str] | None = None,
) -> DesignerResponse:
    accepted = parsed.validation.accepted
    return DesignerResponse(
        round_id=request.round_id,
        seed_id=request.seed.seed_id,
        mode=request.seed.mode,
        candidates=accepted,
        meta=ResponseMeta(
            model=model,
            attempts=attempts,
            requested=request.n_for_this_seed,
            accepted=len(accepted),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            warnings=list(warnings or []),
        ),
    )


# ---------------------------------------------------------------------------
# LangGraph thin adapter (for future parent workflow; not a Designer subgraph)
# ---------------------------------------------------------------------------


class DesignerNodeState(TypedDict, total=False):
    designer_request: DesignerRequest | dict[str, Any]
    designer_response: DesignerResponse | dict[str, Any]


def molecular_designer_node(
    state: DesignerNodeState,
    *,
    client: ChatClient | None = None,
    model: str = DEFAULT_MODEL,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    enable_thinking: bool = DEFAULT_ENABLE_THINKING,
) -> DesignerNodeState:
    """LangGraph-compatible node: request in → DesignerResponse out."""
    raw_req = state["designer_request"]
    request = (
        raw_req
        if isinstance(raw_req, DesignerRequest)
        else DesignerRequest.model_validate(raw_req)
    )
    response = run_designer_for_seed(
        request,
        client=client,
        model=model,
        reasoning_effort=reasoning_effort,
        enable_thinking=enable_thinking,
    )
    return {"designer_response": response}


def make_molecular_designer_node(
    *,
    client: ChatClient | None = None,
    model: str = DEFAULT_MODEL,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    enable_thinking: bool = DEFAULT_ENABLE_THINKING,
):
    """Return a node callable with client/model bound (handy for tests)."""

    def _node(state: DesignerNodeState) -> DesignerNodeState:
        return molecular_designer_node(
            state,
            client=client,
            model=model,
            reasoning_effort=reasoning_effort,
            enable_thinking=enable_thinking,
        )

    return _node
