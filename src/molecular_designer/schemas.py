"""Typed request/response contracts for the Molecular Designer."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SearchMode = Literal["local", "diverse", "explore"]


def validate_smarts_list(patterns: list[str], *, field_name: str) -> list[str]:
    """Require each entry to be a non-empty SMARTS string parseable by RDKit."""
    from rdkit import Chem

    cleaned: list[str] = []
    for idx, pattern in enumerate(patterns):
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError(f"{field_name}[{idx}] must be a non-empty SMARTS string")
        text = pattern.strip()
        if Chem.MolFromSmarts(text) is None:
            raise ValueError(f"{field_name}[{idx}] is not valid SMARTS: {text!r}")
        cleaned.append(text)
    return cleaned


def coerce_smarts_list(patterns: list[str] | None) -> list[str]:
    """Keep only non-empty SMARTS strings that RDKit can parse; drop the rest."""
    from rdkit import Chem

    cleaned: list[str] = []
    for pattern in patterns or []:
        if not isinstance(pattern, str) or not pattern.strip():
            continue
        text = pattern.strip()
        if Chem.MolFromSmarts(text) is None:
            continue
        cleaned.append(text)
    return cleaned


class Goal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str = "F2"
    direction: str = "lower_dock"
    soft_threshold: float | None = None
    notes: str | None = None


class GlobalConstraints(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mw: tuple[float, float] = (250.0, 550.0)
    avoid_smarts: list[str] = Field(default_factory=list)
    avoid_elements: list[str] = Field(default_factory=list)
    notes: str | None = None

    @field_validator("avoid_smarts")
    @classmethod
    def check_avoid_smarts(cls, value: list[str]) -> list[str]:
        return validate_smarts_list(value, field_name="avoid_smarts")


class LineageEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str
    smiles: str | None = None
    dock: float | None = None
    chemprop: float | None = None


class Neighbor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    dock: float | None = None
    source: str | None = None
    tanimoto: float | None = None


class SeedPacket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seed_id: str
    mode: SearchMode
    smiles: str | None = None
    instruction: str
    keep_smarts: list[str] = Field(default_factory=list)
    avoid_smarts: list[str] = Field(default_factory=list)
    sim_to_parent: tuple[float, float] | None = None
    dock: float | None = None
    chemprop: float | None = None

    @field_validator("keep_smarts")
    @classmethod
    def check_keep_smarts(cls, value: list[str]) -> list[str]:
        return validate_smarts_list(value, field_name="keep_smarts")

    @field_validator("avoid_smarts")
    @classmethod
    def check_avoid_smarts(cls, value: list[str]) -> list[str]:
        return validate_smarts_list(value, field_name="avoid_smarts")

    @model_validator(mode="after")
    def validate_mode_fields(self) -> SeedPacket:
        if self.mode == "local":
            if not self.smiles:
                raise ValueError("local mode requires seed.smiles")
            if self.sim_to_parent is None:
                raise ValueError("local mode requires seed.sim_to_parent")
            lo, hi = self.sim_to_parent
            if not (0.0 <= lo <= hi <= 1.0):
                raise ValueError("sim_to_parent must satisfy 0 <= lo <= hi <= 1")
        return self


class DesignerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_id: str
    goal: Goal
    global_constraints: GlobalConstraints = Field(default_factory=GlobalConstraints)
    seed: SeedPacket
    n_for_this_seed: int = Field(gt=0)
    lineage: list[LineageEntry] = Field(default_factory=list)
    retrieved_neighbors: list[Neighbor] = Field(default_factory=list)
    nominate_local_candidate: bool = False


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    parent_seed_id: str
    mode: SearchMode
    note: str = ""
    designer_nominee: bool = False

    @field_validator("smiles")
    @classmethod
    def smiles_nonempty(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("smiles must be non-empty")
        return value.strip()


class ResponseMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str
    attempts: int = Field(ge=1, le=2)
    requested: int
    accepted: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    warnings: list[str] = Field(default_factory=list)


class DesignerResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_id: str
    seed_id: str
    mode: SearchMode
    candidates: list[Candidate]
    meta: ResponseMeta

    @model_validator(mode="after")
    def validate_candidates(self) -> DesignerResponse:
        for cand in self.candidates:
            if cand.parent_seed_id != self.seed_id:
                raise ValueError(
                    f"candidate parent_seed_id {cand.parent_seed_id!r} "
                    f"does not match response seed_id {self.seed_id!r}"
                )
            if cand.mode != self.mode:
                raise ValueError(
                    f"candidate mode {cand.mode!r} does not match response mode {self.mode!r}"
                )
        score_keys = {"dock", "chemprop", "score", "F2_pred", "dock_score"}
        dumped = self.model_dump()
        _assert_no_score_keys(dumped, score_keys)
        return self


def _assert_no_score_keys(payload: Any, score_keys: set[str], path: str = "") -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in score_keys:
                raise ValueError(f"score field {key!r} is not allowed in DesignerResponse")
            _assert_no_score_keys(value, score_keys, f"{path}.{key}" if path else key)
    elif isinstance(payload, list):
        for idx, item in enumerate(payload):
            _assert_no_score_keys(item, score_keys, f"{path}[{idx}]")


class LLMCandidateBatch(BaseModel):
    """Loose schema used to parse the LLM JSON before chemistry filtering."""

    model_config = ConfigDict(extra="ignore")

    round_id: str | None = None
    seed_id: str | None = None
    mode: SearchMode | None = None
    candidates: list[dict[str, Any]]
