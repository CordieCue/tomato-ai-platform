import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, field_validator

load_dotenv()
REDIS_URL = os.getenv("TOMATO_REDIS_URL", "redis://127.0.0.1:6389/0")
EVAL_ENABLED = os.getenv("TOMATO_EVAL_ENABLED", "false").lower() in ("1", "true", "yes")
MAX_OUTPUT = int(os.getenv("TOMATO_MAX_OUTPUT_TOKENS", "4096"))
DEFAULT_OUTPUT = int(os.getenv("TOMATO_DEFAULT_OUTPUT_TOKENS", "512"))
CONTROL_URL = os.getenv("TOMATO_CONTROL_URL", "http://127.0.0.1:8732").rstrip("/")
# Time a request may spend finding a provider that starts answering, across every retry and fallback.
DEADLINE_S = float(os.getenv("TOMATO_DEADLINE_S", "120"))
AGENT_URL = os.getenv("TOMATO_AGENT_URL", "http://127.0.0.1:8733").rstrip("/")
TRACE_PREVIEW = os.getenv("TOMATO_TRACE_PREVIEW", "false").lower() in ("1", "true", "yes")
DEBUG = os.getenv("TOMATO_DEBUG", "false").lower() in ("1", "true", "yes")
POLICIES = Literal["cheapest", "fastest", "quality"]


class Provider(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    model: str = Field(min_length=1)
    base_url: str = Field(pattern=r"^https?://")
    key_env: str = ""
    input_inr: float = Field(ge=0)
    output_inr: float = Field(ge=0)
    cached_inr: float | None = Field(default=None, ge=0)
    quality: float = Field(default=0.5, ge=0, le=1)
    baseline_ms: float = Field(default=1000, ge=0)
    timeout_s: float = Field(default=90, gt=0)  # until the first token
    silence_s: float = Field(default=20, gt=0)  # give up early if no request hears from it and a fallback exists
    idle_timeout_s: float = Field(default=30, gt=0)  # between chunks after it
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"

    def headers(self):
        return {"Authorization": f"Bearer {os.environ[self.key_env]}"} if self.key_env else {}


@lru_cache
def providers():
    config = Path(os.getenv("TOMATO_PROVIDERS", "providers.local.json"))
    items = [Provider(**p) for p in json.loads(config.read_text())]
    for attr in ("name", "model"):
        if len({getattr(p, attr) for p in items}) != len(items) or len(items) < 2:
            raise ValueError("Configure at least two unique provider names and model IDs")
    for p in items:
        if p.key_env and not os.getenv(p.key_env):
            raise ValueError(f"Missing credential for {p.name}")
    return items


class TeamSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)
    name: str = Field(default="Evaluation", min_length=1, max_length=80)
    rpm: int = Field(default=60, ge=0, le=1_000_000)
    budget_inr: float = Field(default=100, ge=0, le=1_000_000_000)
    token_budget: int = Field(default=1_000_000, ge=0, le=10**13)
    policy: POLICIES = "cheapest"
    blocked_topics: list[str] = Field(default_factory=list, max_length=100)
    cache_ttl: int = Field(default=3600, ge=0, le=86400 * 30)
    cache_threshold: float = Field(default=0.78, ge=0, le=1)
    routes: dict[str, POLICIES] = Field(default_factory=dict, max_length=50)

    @field_validator("blocked_topics")
    @classmethod
    def validate_topics(cls, topics):
        if any(not t or len(t) > 128 for t in topics):
            raise ValueError("Topics must contain 1–128 characters")
        return topics
