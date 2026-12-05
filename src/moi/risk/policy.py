"""Risk policy: the typed view of ``config/risk.yaml``."""

from __future__ import annotations

from datetime import date
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, model_validator

from moi.config import CONFIG_DIR


class AccountRules(BaseModel):
    max_drawdown: float = 0.15
    ladder_start: float = 0.075
    min_exposure: float = 0.25
    hwm_window_days: int = 365
    blind_after_days: int = 3


class SleeveRules(BaseModel):
    satellite_cap: float = 0.30
    cluster_cap: float = 0.30
    max_position: float = 0.05


class EntryRules(BaseModel):
    tranches: int = 3
    fast_ma: int = 50
    slow_ma: int = 200
    band: float = 0.02
    confirm_days: int = 5
    rising_lookback: int = 10


class ExitRules(BaseModel):
    trailing_stop: float = 0.20
    stop_lockout_days: int = 28
    # A stop order resting at the broker, this far below the high (0 = none). It is the
    # backstop for when the Mac is off, so it must sit below the rule's own stop.
    broker_stop: float = 0.0

    @model_validator(mode="after")
    def _backstop_below_the_rule(self) -> ExitRules:
        if self.broker_stop and not self.trailing_stop < self.broker_stop < 1:
            raise ValueError(
                f"exit.broker_stop ({self.broker_stop:.0%}) must be wider than "
                f"exit.trailing_stop ({self.trailing_stop:.0%}): it is the backstop"
            )
        return self


class Cluster(BaseModel):
    proxy: str
    universe: bool = False
    weights: dict[str, float] = Field(default_factory=dict)


class Flow(BaseModel):
    """Money moved in (+) or out (-) of the account. Not performance."""

    date: date
    amount: float


class RiskPolicy(BaseModel):
    policy_start: date = date(2026, 12, 4)
    account: AccountRules = Field(default_factory=AccountRules)
    sleeves: SleeveRules = Field(default_factory=SleeveRules)
    entry: EntryRules = Field(default_factory=EntryRules)
    exit: ExitRules = Field(default_factory=ExitRules)
    clusters: dict[str, Cluster] = Field(default_factory=dict)
    # Deposits and withdrawals, from config/flows.local.yaml (private, git-ignored).
    flows: list[Flow] = Field(default_factory=list)

    def net_flows(self, until: date) -> float:
        """Net money added since the policy started, up to and including ``until``."""
        return sum(f.amount for f in self.flows if self.policy_start <= f.date <= until)


FLOWS_FILE = "flows.local.yaml"


def load_policy(path: Path | None = None, flows_path: Path | None = None) -> RiskPolicy:
    """Read the policy file; a missing file yields the built-in defaults.

    Deposits and withdrawals are personal data, so they live next to it in a
    git-ignored file: a list of ``{date: 2027-01-15, amount: -15000}`` entries.
    """
    path = path or CONFIG_DIR / "risk.yaml"
    raw = (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}
    flows_path = flows_path or path.with_name(FLOWS_FILE)
    if flows_path.exists():
        raw["flows"] = yaml.safe_load(flows_path.read_text()) or []
    return RiskPolicy.model_validate(raw)


@lru_cache(maxsize=1)
def get_policy() -> RiskPolicy:
    return load_policy()
