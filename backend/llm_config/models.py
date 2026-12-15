"""Pydantic models for saved endpoints + role assignments."""
from __future__ import annotations
import re
from dataclasses import dataclass
from typing import Literal
from pydantic import BaseModel, Field, field_validator

# Allowed values — kept here as the source of truth for the API.
ROLES = ("chat", "prefill", "vision", "embed", "rerank")

ApiType = Literal["openai", "anthropic", "ollama", "custom"]
Role = Literal["chat", "prefill", "vision", "embed", "rerank"]


def _slugify_name(s: str) -> str:
    """Lowercase, alphanumeric + dashes, max 40 chars. Mirrors the
    convention used elsewhere (sources/util.py) but kept local to
    avoid the cross-package dependency."""
    out = re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    return out[:40]


Locality = Literal["local", "cloud"]

# Auto routing (llm_config/auto.py) reads these per endpoint. They are
# optional on every write: a field left out of an update keeps its stored
# value (store.save_endpoint), so the existing endpoint form can't reset them.
ENDPOINT_ROUTING_FIELDS = ("locality", "data_zone", "jurisdiction", "opted_in", "admit_new")


class SavedEndpoint(BaseModel):
    """One configured upstream endpoint. Stored as an entry in the
    `llm_saved_endpoints` JSON array in the vault."""
    name: str = Field(..., min_length=1, max_length=40)
    base_url: str = Field(..., min_length=1)
    api_type: ApiType
    # None = guessed from the host (localhost, private address, .local,
    # tailnet -> local). See effective_locality().
    locality: Locality | None = None
    # Where data sent here goes, for sensitivity rules: e.g. local,
    # trusted_cloud, public_cloud. None = "local" for a local endpoint,
    # "public_cloud" otherwise (fail closed: unknown cloud is public).
    data_zone: str | None = Field(default=None, max_length=40)
    # Sovereignty, e.g. "US", "EU". None = unknown.
    jurisdiction: str | None = Field(default=None, max_length=20)
    # New endpoints start outside auto routing.
    opted_in: bool = False
    # Models that appear later join auto routing by themselves.
    # None = on for local endpoints, off for cloud.
    admit_new: bool | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _slugify(cls, v: str) -> str:
        slug = _slugify_name(v or "")
        if not slug:
            raise ValueError("name must contain at least one alphanumeric character")
        return slug

    @field_validator("base_url")
    @classmethod
    def _strip_trailing_slash(cls, v: str) -> str:
        return (v or "").rstrip("/")


class RoleAssignment(BaseModel):
    """A single role → endpoint + model binding."""
    role: Role
    endpoint: str  # endpoint name; empty string means "unassigned"
    model: str  # may be empty when role is unassigned


class EndpointWithKey(SavedEndpoint):
    """Used for create/update — carries the API key in the request body."""
    api_key: str | None = None


class EndpointPublic(SavedEndpoint):
    """What we return from GET endpoints — never includes the api_key."""
    api_key_set: bool


class RoleMappingPayload(BaseModel):
    """PUT /api/llm/roles body — full role map at once."""
    roles: list[RoleAssignment]


# ── Task-class routing ────────────────────────────────────────────────
# Each LLM call site declares what KIND of work it is; each task class
# maps to an ordered list of endpoint+model entries (primary, then
# fallbacks tried on 429/5xx/network errors). Replaces the 5 fixed roles.

TASK_CLASSES: dict[str, dict] = {
    "agent": {
        "label": "Agent (tool use)",
        "description": "Chat, autonomous/scheduled jobs and bots — the tool-calling agent loop.",
        "requires": "tools", "inherits": None, "max_entries": 5,
    },
    "code": {
        "label": "Coding",
        "description": "coding_task jobs, and chat turns with code/tracebacks (chat router). Empty = use Agent.",
        "requires": "tools", "inherits": "agent", "max_entries": 5,
    },
    "quick": {
        "label": "Quick chat",
        "description": "Chat router: short conversational turns with no tool intent. Use a fast tool-capable model. Empty = never routed here.",
        "requires": "tools", "inherits": "agent", "max_entries": 5,
    },
    "long_context": {
        "label": "Long context",
        "description": "Chat router: turns whose history won't fit the Agent model's window. Needs a larger context window. Empty = never routed here.",
        "requires": "tools", "inherits": "agent", "max_entries": 5,
    },
    "extract": {
        "label": "Structured extraction",
        "description": "JSON extraction: ingest topics, memory entities, skill scans. Empty = use Summarize, then Agent.",
        "requires": None, "inherits": "summarize", "max_entries": 5,
    },
    "summarize": {
        "label": "Summarize / write",
        "description": "Consolidation, notes, reports. Empty = use Agent.",
        "requires": None, "inherits": "agent", "max_entries": 5,
    },
    "vision": {
        "label": "Vision",
        "description": "Image understanding (uploaded images, OCR assist). Optional.",
        "requires": "vision", "inherits": None, "max_entries": 5,
    },
    "image_gen": {
        "label": "Image generation",
        "description": "generate_image tool — OpenAI-compatible /images/generations. Optional.",
        "requires": "image_gen", "inherits": None, "max_entries": 5,
    },
    "embed": {
        "label": "Embeddings",
        "description": "Semantic memory. Exactly one model — switching invalidates stored vectors, so no fallback.",
        "requires": "embedding", "inherits": None, "max_entries": 1,
    },
    "rerank": {
        "label": "Reranker",
        "description": "Re-orders retrieval results. Optional.",
        "requires": None, "inherits": None, "max_entries": 1,
    },
}

TaskClass = Literal["agent", "code", "quick", "long_context", "extract", "summarize", "vision", "image_gen", "embed", "rerank"]

# Legacy role -> task class (for resolve_role() back-compat and migration).
ROLE_TO_CLASS = {"chat": "agent", "prefill": "summarize", "vision": "vision",
                 "embed": "embed", "rerank": "rerank"}


class RouteEntry(BaseModel):
    endpoint: str = Field(..., min_length=1)
    model: str = Field(..., min_length=1)


class RoutesPayload(BaseModel):
    """PUT /api/llm/routes — full routing table. Classes left out are cleared."""
    routes: dict[TaskClass, list[RouteEntry]]


Tier = Literal["fast", "standard", "frontier"]
TIERS: tuple[str, ...] = ("fast", "standard", "frontier")


class ModelProfile(BaseModel):
    """What a model can do. Seeded from llm_config.known_models, editable."""
    context_window: int | None = None
    tools: bool = False
    vision: bool = False
    image_gen: bool = False
    embedding: bool = False
    tier: Tier = "standard"
    notes: str = ""
    reasoning: bool = False
    cost_in: float | None = Field(default=None, ge=0)    # USD per 1M input tokens; None = unknown
    cost_out: float | None = Field(default=None, ge=0)   # USD per 1M output tokens
    params_b: float | None = Field(default=None, ge=0)   # model size, billions of parameters
    quantization: str | None = None
    rpm: int | None = Field(default=None, ge=0)          # requests/min; your entry wins over headers
    tpm: int | None = Field(default=None, ge=0)          # tokens/min
    tags: list[str] = Field(default_factory=list)
    # user = edited in the UI; endpoint = advertised by the model server's
    # /models (or Ollama /api/show); known = guessed from the model name.
    source: Literal["known", "user", "endpoint", "unknown"] = "unknown"


class ProfilesPayload(BaseModel):
    """PUT /api/llm/profiles — user edits keyed "endpoint/model"."""
    profiles: dict[str, ModelProfile]


# ── Auto routing ──────────────────────────────────────────────────────

Sensitivity = Literal["public", "internal", "confidential", "restricted"]
Urgency = Literal["background", "normal", "urgent"]
Difficulty = Literal["easy", "normal", "hard"]
SENSITIVITIES: tuple[str, ...] = ("public", "internal", "confidential", "restricted")
URGENCIES: tuple[str, ...] = ("background", "normal", "urgent")
# Classes auto mode never builds (switching corrupts stored vectors).
NEVER_AUTO = ("embed", "rerank")


@dataclass(frozen=True)
class RouteHints:
    """What a call says about itself, beside its task class. Most specific
    setting wins: API call, then conversation, then class/job-type default."""
    est_tokens: int | None = None
    need_vision: bool = False
    sensitivity: str = "internal"
    urgency: str = "normal"
    profile: str | None = None
    difficulty: str | None = None   # phase 4; unused for now

    def key(self) -> tuple:
        # est_tokens only matters through the window filter, so bucket it to
        # keep the route cache useful.
        bucket = None if not self.est_tokens else (self.est_tokens // 8000 + 1) * 8000
        return (bucket, self.need_vision, self.sensitivity, self.urgency, self.profile, self.difficulty)

    def public(self) -> dict:
        return {"est_tokens": self.est_tokens, "need_vision": self.need_vision,
                "sensitivity": self.sensitivity, "urgency": self.urgency,
                "profile": self.profile, "difficulty": self.difficulty}


class RoutingProfile(BaseModel):
    """A named set of ranking weights plus hard limits."""
    label: str = ""
    weights: dict[Literal["quality", "cost", "local", "speed", "reliability"], float] = Field(default_factory=dict)
    zones: list[str] | None = None            # allowed data zones (None = any the sensitivity allows)
    jurisdictions: list[str] | None = None    # allowed jurisdictions (None = any; unknown fails a set list)
    max_cost_out_per_mtok: float | None = Field(default=None, ge=0)
    max_cost_per_call: float | None = Field(default=None, ge=0)
    min_tier: Tier | None = None
    local_only: bool = False


class ClassPolicy(BaseModel):
    """Auto-mode settings for one task class."""
    profile: str | None = None
    pins: list[RouteEntry] = Field(default_factory=list)
    pins_only: bool = False
    min_tier: Tier | None = None
    target_tier: Tier | None = None
    allow: list[str] = Field(default_factory=list)    # "endpoint/model" or "endpoint/*"
    deny: list[str] = Field(default_factory=list)
    prefer: list[str] = Field(default_factory=list)
    max_entries: int | None = Field(default=None, ge=1, le=5)
    sensitivity: Sensitivity | None = None    # default sensitivity for calls of this class
    urgency: Urgency | None = None


class JobTypePolicy(BaseModel):
    """Default hints for one job type (autonomous_task, coding_task, ...)."""
    sensitivity: Sensitivity | None = None
    urgency: Urgency | None = None
    profile: str | None = None


class GlobalPolicy(BaseModel):
    allow_unverified: bool = False
    max_cost_out_per_mtok: float | None = Field(default=None, ge=0)
    skip_endpoints: list[str] = Field(default_factory=list)
    skip_models: list[str] = Field(default_factory=list)   # "endpoint/model" or bare model id
    local_only: bool = False
    trusted_zones: list[str] = Field(default_factory=lambda: ["trusted_cloud"])


class AutoPolicy(BaseModel):
    """vault llm_auto_policy. ``version`` goes up on every write and is part
    of the route cache key."""
    version: int = 0
    mode: Literal["manual", "auto"] = "manual"
    shadow: bool = False
    pins_seeded: bool = False       # pins were copied from the manual routes once
    default_sensitivity: Sensitivity = "internal"
    global_: GlobalPolicy = Field(default_factory=GlobalPolicy, alias="global")
    sensitivity_zones: dict[str, list[str]] = Field(default_factory=dict)
    profiles: dict[str, RoutingProfile] = Field(default_factory=dict)
    classes: dict[str, ClassPolicy] = Field(default_factory=dict)
    job_types: dict[str, JobTypePolicy] = Field(default_factory=dict)

    model_config = {"populate_by_name": True}

    @field_validator("classes")
    @classmethod
    def _known_classes(cls, v: dict) -> dict:
        for name in v:
            if name not in TASK_CLASSES:
                raise ValueError(f"unknown task class {name!r}")
        return v

    def dump(self) -> dict:
        return self.model_dump(by_alias=True, mode="json")
