"""Loads gateway.yaml: which models exist, which routes use them, and the reliability settings."""
import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typo in the YAML should fail at startup


class Target(Strict):
    """One model at one provider."""
    provider: Literal["anthropic", "openai", "ollama"]
    model: str
    timeout_s: float = Field(gt=0)
    input_usd_per_mtok: float = Field(ge=0)
    output_usd_per_mtok: float = Field(ge=0)
    options: dict = {}  # provider-specific settings, e.g. effort or num_ctx

    def cost_usd(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input_usd_per_mtok
                + output_tokens * self.output_usd_per_mtok) / 1_000_000

    @property
    def is_paid(self) -> bool:
        return self.input_usd_per_mtok > 0 or self.output_usd_per_mtok > 0


class Retry(Strict):
    max_attempts: int = Field(2, ge=1)   # per target, including the first try
    backoff_base_s: float = Field(0.5, ge=0)
    backoff_max_s: float = Field(4.0, ge=0)
    deadline_s: float = Field(60.0, gt=0)  # for the whole request, all targets together


class Breaker(Strict):
    window: int = Field(20, ge=1)      # judge a target by its last calls, this many
    min_calls: int = Field(15, ge=1)   # but not before there are this many
    failure_rate: float = Field(0.75, gt=0, le=1)  # open when at least this share failed
    max_timeouts: int = Field(5, ge=1)  # or after this many timeouts without a good answer
    cooldown_s: float = Field(30.0, gt=0)

    @model_validator(mode="after")
    def window_holds_min_calls(self):
        if self.min_calls > self.window:
            raise ValueError("min_calls can't be larger than window, or the circuit would never open")
        return self


class Config(Strict):
    targets: dict[str, Target]
    routes: dict[str, list[str]]  # route name -> targets to try, in order
    retry: Retry = Retry()
    breaker: Breaker = Breaker()

    @model_validator(mode="after")
    def routes_use_known_targets(self):
        for route, names in self.routes.items():
            if not names:
                raise ValueError(f"route '{route}' has no targets")
            for name in names:
                if name not in self.targets:
                    raise ValueError(f"route '{route}' uses unknown target '{name}'")
        return self


def load_config(path: str | None = None) -> Config:
    path = path or os.getenv("GATEWAY_CONFIG", "gateway.yaml")
    return Config.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))
