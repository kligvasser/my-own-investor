"""The White Swan map: drivers, categories and thresholds (``config/swan.yaml``)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from moi.config import CONFIG_DIR

KINDS = (
    "event",
    "data",
    "guidance",
    "policy",
    "deal",
    "flow",
    "opinion",
    "price_move",
    "promo",
    "other",
)


class _Strict(BaseModel):
    """A misspelt key must fail loudly: ``lag_day: 45`` silently ignored would let a
    sensor read data weeks before it was published."""

    model_config = ConfigDict(extra="forbid")


class Sensor(_Strict):
    """A market reading of a driver, computed from stored data (no model involved)."""

    type: Literal["series", "crowding"] = "series"
    series: str | None = None
    days: int = Field(default=91, gt=0)
    pct: bool = False  # measure the % change, not the absolute change
    # Default rule: the change is unusual against its own history (|z| at or above `z`
    # over `history_days`). Self-calibrating, so there is no per-series threshold to
    # tune. `up_at` / `down_at` replace it with fixed levels when both are given.
    z: float = Field(default=1.0, gt=0)
    history_days: int = Field(default=1095, gt=0)
    up_at: float | None = None
    down_at: float | None = None
    invert: bool = False  # the series rising means the driver is going DOWN
    # Publication lag, counted from the observation date: never use an observation
    # before it was public.
    lag_days: int = Field(default=1, ge=0)
    # crowding sensor
    proxy: str | None = None
    stretch: float = 0.25  # proxy this far above its 200-day average = crowded
    median_52w: float = 1.0  # median 52-week return of the stock universe = crowded
    washout: float = -0.10  # proxy this far below its 200-day average = washed out

    @model_validator(mode="after")
    def _check(self) -> Sensor:
        if self.type == "series" and not self.series:
            raise ValueError("swan.yaml: a series sensor needs `series`")
        if self.type == "crowding" and not self.proxy:
            raise ValueError("swan.yaml: a crowding sensor needs `proxy`")
        if (self.up_at is None) != (self.down_at is None):
            raise ValueError("swan.yaml: give both `up_at` and `down_at`, or neither")
        return self


class Driver(_Strict):
    name: str
    question: str
    up: str
    down: str
    sensor: Sensor | None = None


class Category(_Strict):
    name: str
    proxy: str
    universe: bool = False
    tickers: list[str] = []
    exposures: dict[str, int] = Field(min_length=1)


class SwanConfig(_Strict):
    mode: Literal["shadow", "binding"] = "shadow"
    model: str = "claude-haiku-5-5"
    prompt_version: int = 1
    batch_size: int = Field(default=60, ge=1)
    max_stories_per_run: int = Field(default=900, ge=1)
    window_days: int = Field(default=28, gt=0)
    baseline_days: int = Field(default=91, gt=0)
    min_stories: int = Field(default=4, ge=1)
    threshold: float = Field(default=0.30, gt=0)
    # A gate that needs zero weeks of evidence would block everything, always.
    persist_weeks: int = Field(default=2, ge=1)
    block_at: float = Field(default=-0.25, lt=0)
    tilt_at: float = Field(default=0.25, gt=0)
    kind_weights: dict[str, float] = {}
    drivers: dict[str, Driver] = {}
    categories: dict[str, Category] = {}

    @model_validator(mode="after")
    def _check(self) -> SwanConfig:
        for key, cat in self.categories.items():
            unknown = set(cat.exposures) - set(self.drivers)
            if unknown:
                raise ValueError(f"swan.yaml: category {key} names unknown drivers {unknown}")
            if any(sign not in (-1, 1) for sign in cat.exposures.values()):
                raise ValueError(f"swan.yaml: category {key} exposures must be +1 or -1")
        unknown_kinds = set(self.kind_weights) - set(KINDS)
        if unknown_kinds:
            raise ValueError(f"swan.yaml: unknown story kinds {unknown_kinds}")
        return self

    @property
    def binding(self) -> bool:
        return self.mode == "binding"


def load_swan_config(path: Path | None = None) -> SwanConfig:
    path = path or CONFIG_DIR / "swan.yaml"
    if not path.exists():
        return SwanConfig()
    return SwanConfig.model_validate(yaml.safe_load(path.read_text()) or {})


@lru_cache(maxsize=1)
def get_swan_config() -> SwanConfig:
    return load_swan_config()
