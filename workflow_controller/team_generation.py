"""Connect the team's per-seed Designer to resumable, bounded NRP calls."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from importlib.metadata import version
import json
from pathlib import Path
from types import SimpleNamespace

from molecular_designer.designer import (
    DesignerGenerationError,
    NRP_BASE_URL,
    run_designer_for_seed,
)
from molecular_designer.schemas import (
    DesignerRequest,
    DesignerResponse,
    GlobalConstraints,
    Goal,
    ResponseMeta,
    SeedPacket,
)
from strategy_planner.schemas import N_WORKERS, PlannerResponse, WorkerPacket

from .generation import read_api_key
from .state import digest, file_hash, write_json

def saved_usage(directory):
    """Count reserved calls, including uncertain outcomes and cached repair responses."""
    calls, tokens = [], {}
    complete = True
    for request in sorted(directory.glob("worker_*/attempt_*/request.json")):
        response = request.with_name("response.json")
        payload = json.loads(response.read_text()) if response.exists() else {}
        usage = payload.get("usage") or {}
        complete &= bool(usage) and usage.get("total_tokens") is not None
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if usage.get(key) is not None:
                tokens[key] = tokens.get(key, 0) + usage[key]
        calls.append({"attempt": str(request.parent.relative_to(directory)),
                      "response_id": payload.get("id"), "response_model": payload.get("model"),
                      "response_saved": response.exists()})
    # Legacy seed_* paths still count if present.
    for request in sorted(directory.glob("seed_*/attempt_*/request.json")):
        response = request.with_name("response.json")
        payload = json.loads(response.read_text()) if response.exists() else {}
        usage = payload.get("usage") or {}
        complete &= bool(usage) and usage.get("total_tokens") is not None
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if usage.get(key) is not None:
                tokens[key] = tokens.get(key, 0) + usage[key]
        calls.append({"attempt": str(request.parent.relative_to(directory)),
                      "response_id": payload.get("id"), "response_model": payload.get("model"),
                      "response_saved": response.exists()})
    return {"api_calls": len(calls), "tokens": tokens or None,
            "token_usage_complete": bool(calls) and complete, "calls": calls}


class _RecordedClient:
    """Wrap the Designer's client protocol without changing its prompt/repair logic."""
    def __init__(self, owner, request, directory):
        self.owner, self.request, self.directory = owner, request, directory
        self.attempt = 0
        self.chat = SimpleNamespace(completions=self)

    def create(self, **kwargs):
        self.attempt += 1
        if self.attempt > self.owner.max_attempts:
            raise RuntimeError("Designer exceeded its API attempt budget")
        work = self.directory / f"attempt_{self.attempt:02d}"
        work.mkdir(parents=True, exist_ok=True)
        request = {**kwargs, "max_tokens": self.owner.max_output_tokens,
                   "temperature": self.owner.temperature}
        request_path, response_path = work / "request.json", work / "response.json"
        error_path = work / "error.json"
        if request_path.exists():
            if json.loads(request_path.read_text()) != request:
                raise RuntimeError("Recorded Designer request differs; use a new run ID")
            if response_path.exists():
                payload = json.loads(response_path.read_text())
            else:
                raise RuntimeError(
                    "An NRP attempt has no saved response; no automatic retry. Use a new run ID deliberately."
                )
        else:
            payload = self._call_nrp(request, request_path, response_path, error_path)

        choices = payload.get("choices", [])
        if len(choices) != 1:
            raise ValueError("NRP response is incomplete; inspect the saved response")
        finish_reason = choices[0].get("finish_reason")
        message = choices[0].get("message", {})
        if message.get("refusal") or message.get("tool_calls"):
            raise ValueError("NRP returned a refusal or tool call")
        content = message.get("content")
        if not isinstance(content, str):
            raise ValueError("NRP returned no text")
        if finish_reason == "length":
            # Truncation is common under concurrent load; keep the raw response on disk
            # but feed a compact schema stub so Designer repair / allow_partial can run
            # instead of aborting the whole 10-worker round.
            content = json.dumps(
                {
                    "round_id": self.request.round_id,
                    "seed_id": self.request.seed.seed_id,
                    "mode": self.request.seed.mode,
                    "candidates": [],
                    "meta_error": "truncated_at_max_tokens",
                }
            )
        elif finish_reason != "stop":
            raise ValueError("NRP response is incomplete; inspect the saved response")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
                               usage=SimpleNamespace(**(payload.get("usage") or {})))

    def record_validation(self, attempt, parsed):
        work = self.directory / f"attempt_{attempt:02d}"
        write_json(work / "validation.json", {
            "accepted": [c.model_dump(mode="json") for c in parsed.validation.accepted],
            "rejected": [asdict(c) for c in parsed.validation.rejected], "reasons": parsed.reasons,
        })

    def _call_nrp(self, request, request_path, response_path, error_path):
        client = self.owner.client
        if client is None:
            from openai import OpenAI
            client = OpenAI(
                api_key=read_api_key(
                    self.owner.env_file,
                    key_name=getattr(self.owner, "api_key_env", "NRP_LLM_API_KEY"),
                ),
                base_url=NRP_BASE_URL,
                timeout=180,
                max_retries=0,
            )
            self.owner.client = client
        try:
            from .nrp_llm_semaphore import run_with_nrp_llm_slot
            # Acquire slot first so a Ctrl+C while waiting does not poison resume
            # with a request.json and no response. Hard timeout frees hung slots.
            def _create():
                if not request_path.exists():
                    write_json(request_path, request)
                return client.chat.completions.create(**request).model_dump(mode="json")

            payload = run_with_nrp_llm_slot(_create)
            write_json(response_path, payload)
            return payload
        except Exception as exc:
            write_json(error_path, {"error_type": type(exc).__name__,
                                    "http_status": getattr(exc, "status_code", None)})
            raise RuntimeError(f"NRP request failed ({type(exc).__name__}); see saved artifacts") from None


def worker_to_designer_request(
    worker: WorkerPacket,
    *,
    round_id: str,
    target: str,
    soft_threshold: float | None,
    global_avoid_smarts: list[str],
    mw: tuple[float, float],
    neighbors: list[dict],
    local_sim_default: tuple[float, float] = (0.4, 0.7),
    strip_keep_smarts: bool = False,
    lineage=None,
) -> DesignerRequest:
    """Map one planner worker packet onto a DesignerRequest."""
    seed_id = worker.seed_id or worker.worker_id
    sim = worker.sim_to_parent
    if worker.mode == "local" and sim is None:
        sim = local_sim_default
    keep = [] if strip_keep_smarts else list(worker.keep_smarts)
    seed = SeedPacket(
        seed_id=seed_id,
        mode=worker.mode,
        smiles=worker.smiles,
        instruction=worker.instruction,
        keep_smarts=keep,
        avoid_smarts=list(worker.avoid_smarts),
        sim_to_parent=sim,
        dock=worker.dock,
        chemprop=worker.chemprop,
    )
    return DesignerRequest(
        round_id=round_id,
        goal=Goal(target=target, direction="lower_dock", soft_threshold=soft_threshold),
        global_constraints=GlobalConstraints(
            mw=mw,
            avoid_smarts=list(global_avoid_smarts),
            notes="Screening policy from team chemistry filters.",
        ),
        seed=seed,
        n_for_this_seed=worker.n_propose,
        lineage=lineage or [],
        retrieved_neighbors=[
            {
                "smiles": row["smiles"] if "smiles" in row else row["canonical_smiles"],
                "dock": row.get("dock") or (row.get("measurement") or {}).get("score"),
                "source": row.get("source") or "earlier docking in this run",
            }
            for row in neighbors
            if (row.get("smiles") or row.get("canonical_smiles"))
        ],
    )


class TeamGenerator:
    """Run planned Designer workers (default: 10 concurrent) with soft partial exhaustion.

    Only local edits claim a store parent_id (must be a known molecule). Diverse/explore
    may still receive parent SMILES in the Designer seed packet (e.g. DOCKSTRING reseeds)
    but emit parent_id=null so screening does not reject unknown reseed_* IDs.
    """
    def __init__(self, chemistry, model="qwen3-small", max_output_tokens=6000,
                 temperature=0.8, max_attempts=1, search_mode="diverse",
                 env_file=None, client=None, max_workers=N_WORKERS, allow_partial=False,
                 use_designer_memory=False, api_key_env="NRP_LLM_API_KEY"):
        if type(use_designer_memory) is not bool:
            raise ValueError("use_designer_memory must be boolean")
        self.use_designer_memory = use_designer_memory
        if type(max_attempts) is not int or max_attempts not in {1, 2}:
            raise ValueError("max_attempts must be 1 or 2 (per seed)")
        if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= 32000:
            raise ValueError("max_output_tokens must be between 1 and 32000")
        if search_mode not in {"local", "diverse", "explore"}:
            raise ValueError("Unknown Designer search_mode")
        if (not isinstance(model, str) or not model.strip() or type(temperature) not in {int, float}
                or not 0 <= temperature <= 2):
            raise ValueError("Invalid generation model or temperature")
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be a positive int")
        if not isinstance(api_key_env, str) or not api_key_env.strip():
            raise ValueError("api_key_env must be a non-empty string")
        self.chemistry, self.model, self.max_output_tokens = chemistry, model, max_output_tokens
        self.temperature, self.max_attempts, self.search_mode = temperature, max_attempts, search_mode
        self.env_file, self.client = env_file, client
        self.api_key_env = api_key_env.strip()
        self.max_workers = max_workers
        self.allow_partial = bool(allow_partial)
        self.planner_settings = None
        self.nominate_local_candidate = False
        import molecular_designer
        sources = Path(molecular_designer.__file__).parent.glob("*.py")
        self.signature = {
            "backend": "team_molecular_designer_v1", "base_url": NRP_BASE_URL, "model": model,
            "max_output_tokens": max_output_tokens, "temperature": temperature,
            "max_attempts_per_seed": max_attempts, "search_mode": search_mode,
            "max_workers": max_workers, "allow_partial": self.allow_partial,
            "enable_thinking": False, "openai_sdk": version("openai"),
            "pydantic": version("pydantic"), "chemistry": chemistry.signature,
            "source_sha256": digest({p.name: file_hash(p) for p in sources}),
            "adapter_sha256": file_hash(Path(__file__)),
        }

        if use_designer_memory:
            from experiment_memory import critic_cases, designer_context, structure_context, verified_edits
            self.signature["designer_memory"] = {m.__name__: file_hash(Path(m.__file__)) for m in
                                                (critic_cases, designer_context, structure_context, verified_edits)}

    def _empty_worker_response(self, request, *, reasons: list[str], attempts: int | None = None):
        """Stub DesignerResponse when a worker hard-fails; keeps the round alive."""
        warnings = [f"worker failed: {r}" for r in (reasons or ["unknown Designer failure"])]
        return DesignerResponse(
            round_id=request.round_id,
            seed_id=request.seed.seed_id,
            mode=request.seed.mode,
            candidates=[],
            meta=ResponseMeta(
                model=self.model,
                attempts=attempts or self.max_attempts,
                requested=request.n_for_this_seed,
                accepted=0,
                warnings=warnings,
            ),
        )

    def _run_one_worker(self, index, worker, request, directory):
        if self.nominate_local_candidate and request.seed.mode == "local":
            request = request.model_copy(update={"nominate_local_candidate": True})
        request_path = directory / "designer_request.json"
        request_data = request.model_dump(mode="json")
        if request_path.exists() and json.loads(request_path.read_text()) != request_data:
            raise RuntimeError("Recorded Designer request differs; use a new run ID")
        write_json(request_path, request_data)
        client = _RecordedClient(self, request, directory)
        try:
            response = run_designer_for_seed(
                request,
                client=client,
                model=self.model,
                max_attempts=self.max_attempts,
                filter_config=self.chemistry.filter_config,
                allow_partial=self.allow_partial,
                record_validation=client.record_validation,
            )
        except DesignerGenerationError as exc:
            response = self._empty_worker_response(
                request, reasons=list(exc.reasons) or [str(exc)], attempts=self.max_attempts
            )
        except Exception as exc:
            # Soft-fail: NRP/transport/parse hard errors must not abort the round.
            response = self._empty_worker_response(
                request,
                reasons=[f"{type(exc).__name__}: {exc}"],
                attempts=self.max_attempts,
            )
        payload = response.model_dump(mode="json")
        write_json(directory / "designer_response.json", payload)
        return index, worker, payload, response

    def _generate_legacy(self, context, workdir):
        """Evenly split max_proposals across configured seeds (pre-planner tests/smoke)."""
        seeds = context["seeds"]
        if not seeds or len(seeds) > context["max_proposals"]:
            raise ValueError("Team generation requires 1..max_proposals seeds")
        counts, remainder = divmod(context["max_proposals"], len(seeds))
        proposals, responses = [], []
        try:
            for index, seed in enumerate(seeds):
                directory = workdir / f"seed_{index + 1:03d}"
                request = DesignerRequest.model_validate({
                    "round_id": workdir.parent.name,
                    "goal": {"target": context["target"], "direction": "lower_dock"},
                    "global_constraints": {
                        "mw": [self.chemistry.limits["min_mw"], self.chemistry.limits["max_mw"]],
                        "notes": "Screening policy: " + json.dumps(self.chemistry.signature["filters"]),
                    },
                    "seed": {"seed_id": seed["candidate_id"], "smiles": seed["canonical_smiles"],
                             "mode": self.search_mode, "sim_to_parent": [0.0, 1.0],
                             "instruction": "Propose distinct molecules; do not copy the seed. Specify stereochemistry."},
                    "n_for_this_seed": counts + (index < remainder),
                    "retrieved_neighbors": [
                        {"smiles": row["canonical_smiles"], "dock": row["measurement"]["score"],
                         "source": "earlier docking in this run"}
                        for row in context.get("previous_results", [])
                        if row.get("status") == "completed" and row.get("measurement")
                    ],
                })
                _, _, payload, response = self._run_one_worker(index, None, request, directory)
                responses.append(payload)
                proposals.extend({"smiles": c.smiles,
                                  "parent_id": c.parent_seed_id if c.mode == "local" else None,
                                  "hypothesis": c.note,
                                  "generation_source": "designer"} for c in response.candidates)
        finally:
            write_json(workdir / "usage.json", saved_usage(workdir))
        return {"proposals": proposals, "usage": saved_usage(workdir), "designer_responses": responses}

    def generate(self, context, workdir):
        workdir.mkdir(parents=True, exist_ok=True)
        plan_payload = context.get("planner_response")
        if plan_payload is None:
            if self.use_designer_memory:
                raise ValueError("Designer Memory requires planned worker assignments")
            return self._generate_legacy(context, workdir)

        plan = (
            plan_payload
            if isinstance(plan_payload, PlannerResponse)
            else PlannerResponse.model_validate(plan_payload)
        )
        if plan.stop:
            write_json(workdir / "usage.json", {"api_calls": 0, "tokens": None,
                                                "token_usage_complete": True, "calls": []})
            return {"proposals": [], "usage": saved_usage(workdir), "designer_responses": [],
                    "warnings": [plan.stop_reason or "planner stopped"],
                    "planner_response": plan.model_dump(mode="json")}

        workers = plan.workers
        expected = int((self.planner_settings or {}).get("n_workers", N_WORKERS))
        if len(workers) != expected:
            raise ValueError(f"Planner must emit {expected} workers")
        if context["max_proposals"] < sum(w.n_propose for w in workers):
            raise ValueError("Planner n_propose exceeds max_proposals")

        round_id = workdir.parent.name
        mw = (self.chemistry.limits["min_mw"], self.chemistry.limits["max_mw"])
        soft_threshold = (context.get("goal") or {}).get("soft_threshold")
        global_avoid = list((plan.round_spec.global_avoid_smarts if plan.round_spec else []) or [])
        local_sim = (
            plan.round_spec.local_sim_to_parent if plan.round_spec else (0.4, 0.7)
        )
        neighbors = [
            row for row in context.get("previous_results", [])
            if row.get("status") == "completed" and row.get("measurement")
        ]
        niche_meta = (plan.meta or {}).get("niche_slots") or {}
        niche_slots = niche_meta.get("slots") if isinstance(niche_meta, dict) else None
        niche_ids = {
            s.get("seed_id")
            for s in (niche_slots or [])
            if isinstance(s, dict) and s.get("seed_id")
        }
        niche_smiles = {
            s.get("smiles")
            for s in (niche_slots or [])
            if isinstance(s, dict) and s.get("smiles")
        }

        jobs = []
        for index, worker in enumerate(workers):
            directory = workdir / f"worker_{index + 1:03d}"
            directory.mkdir(parents=True, exist_ok=True)
            # Local uses run elites; diverse/explore may already carry DOCKSTRING parents.
            worker_packet = worker
            if worker.mode in {"diverse", "explore"} and worker.smiles:
                # Ensure Designer gets a similarity band when the planner omitted it.
                if worker.sim_to_parent is None:
                    default_sim = (0.25, 0.55) if worker.mode == "diverse" else (0.0, 0.40)
                    worker_packet = worker.model_copy(update={"sim_to_parent": default_sim})
            is_niche = (
                worker_packet.seed_id in niche_ids
                or (worker_packet.smiles is not None and worker_packet.smiles in niche_smiles)
            )
            request = worker_to_designer_request(
                worker_packet,
                round_id=round_id,
                target=context["target"],
                soft_threshold=soft_threshold,
                global_avoid_smarts=global_avoid,
                mw=mw,
                neighbors=neighbors,
                local_sim_default=local_sim,
                strip_keep_smarts=is_niche,
                lineage=context["designer_lineages"].get(worker.worker_id) if self.use_designer_memory else None,
            )
            jobs.append((index, worker_packet, request, directory))

        results = [None] * len(jobs)
        warnings = []
        try:
            # Allow concurrent Designer calls up to the planner topology (widen may be >10).
            pool_cap = max(self.max_workers, expected)
            with ThreadPoolExecutor(max_workers=min(pool_cap, len(jobs))) as pool:
                futures = {
                    pool.submit(self._run_one_worker, index, worker, request, directory): index
                    for index, worker, request, directory in jobs
                }
                for future in as_completed(futures):
                    index, worker, payload, response = future.result()
                    results[index] = (worker, payload, response)
                    if response.meta.warnings:
                        warnings.extend(
                            f"{worker.worker_id}: {w}" for w in response.meta.warnings
                        )
        finally:
            write_json(workdir / "usage.json", saved_usage(workdir))

        proposals, responses = [], []
        for item in results:
            if item is None:
                raise RuntimeError("Worker result missing after concurrent generation")
            worker, payload, response = item
            responses.append(payload)
            proposals.extend({
                "smiles": c.smiles,
                "parent_id": c.parent_seed_id if c.mode == "local" else None,
                "hypothesis": c.note,
                "generation_source": "designer",
                "search_mode": c.mode,
                **({"designer_nominee": True} if c.designer_nominee else {}),
            } for c in response.candidates)

        return {
            "proposals": proposals,
            "usage": saved_usage(workdir),
            "designer_responses": responses,
            "warnings": warnings,
            "planner_response": plan.model_dump(mode="json"),
        }
