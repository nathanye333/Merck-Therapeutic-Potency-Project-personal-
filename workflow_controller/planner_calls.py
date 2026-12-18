"""Durable, bounded Planner calls inside the experiment controller."""
import json
from types import SimpleNamespace

from strategy_planner.planner import _exception_is_retriable
from .state import write_json


class RecordedPlannerClient:
    """Reserve every call before sending; replay responses, never uncertain requests.

    Parse repairs may use a distinct reserved attempt. Retriable transport failures
    (timeouts, connection, 429/5xx) are re-raised as the original exception so
    ``run_planner`` can retry / rules-fallback. A reserved attempt with no saved
    response is never resent on resume.
    """

    owns_nrp_timeout = True

    def __init__(self, directory, *, client=None, env_file=None, max_attempts=2,
                 max_output_tokens=6000, api_key_env="NRP_LLM_API_KEY"):
        self.directory, self.client, self.env_file = directory, client, env_file
        self.api_key_env = (api_key_env or "NRP_LLM_API_KEY").strip()
        self.max_attempts, self.max_output_tokens = max_attempts, max_output_tokens
        self.attempt = 0
        self.chat = SimpleNamespace(completions=self)

    def create(self, **request):
        self.attempt += 1
        if self.attempt > self.max_attempts:
            raise RuntimeError("Planner exceeded its API attempt budget")
        request = {**request, "max_tokens": self.max_output_tokens}
        directory = self.directory / f"attempt_{self.attempt:02d}"
        directory.mkdir(parents=True, exist_ok=True)
        request_path, response_path = directory / "request.json", directory / "response.json"
        error_path = directory / "error.json"
        if request_path.exists():
            if json.loads(request_path.read_text()) != request:
                raise RuntimeError("Recorded Planner request differs; use a new run ID")
            if not response_path.exists():
                if error_path.is_file() and json.loads(error_path.read_text()).get("error_type") == "TimeoutError":
                    raise TimeoutError("Recorded Planner attempt exceeded its deadline")
                raise RuntimeError("A Planner attempt has no saved response; no automatic retry. Use a new run ID deliberately.")
            payload = json.loads(response_path.read_text())
        else:
            if self.client is None:
                from molecular_designer.designer import load_nrp_client
                self.client = load_nrp_client(self.env_file, key_name=self.api_key_env)
            try:
                from .nrp_llm_semaphore import run_with_nrp_llm_slot

                def _create():
                    if not request_path.exists():
                        write_json(request_path, request)
                    return self.client.chat.completions.create(**request).model_dump(mode="json")

                payload = run_with_nrp_llm_slot(_create)
                write_json(response_path, payload)
            except Exception as exc:
                write_json(error_path, {
                    "error_type": type(exc).__name__, "http_status": getattr(exc, "status_code", None),
                })
                # Keep original type so run_planner retry / rules_fallback can see it.
                if _exception_is_retriable(exc):
                    raise
                raise RuntimeError(
                    f"Planner request failed ({type(exc).__name__}); see saved artifacts"
                ) from None
        choices = payload.get("choices") or []
        if len(choices) != 1:
            raise ValueError("Planner response is incomplete; inspect the saved response")
        choice = choices[0]
        message = choice.get("message") or {}
        if message.get("refusal") or message.get("tool_calls"):
            raise ValueError("Planner returned a refusal or tool call")
        if choice.get("finish_reason") not in {"stop", "length"} or not isinstance(message.get("content"), str):
            raise ValueError("Planner response is incomplete; inspect the saved response")
        # An incomplete answer must take the explicit repair/fallback path.
        content = message["content"] if choice["finish_reason"] == "stop" else ""
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
                               usage=SimpleNamespace(**(payload.get("usage") or {})))

    def usage(self):
        calls, tokens, complete = [], {}, True
        for path in sorted(self.directory.glob("attempt_*/request.json")):
            response = path.with_name("response.json")
            payload = json.loads(response.read_text()) if response.exists() else {}
            usage = payload.get("usage") or {}
            complete &= usage.get("total_tokens") is not None
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                if usage.get(key) is not None:
                    tokens[key] = tokens.get(key, 0) + usage[key]
            calls.append({"attempt": path.parent.name, "response_saved": response.exists(),
                          "response_id": payload.get("id"), "response_model": payload.get("model")})
        return {"api_calls": len(calls), "tokens": tokens or None,
                "token_usage_complete": bool(calls) and complete, "calls": calls}
