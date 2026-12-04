"""Event study: does the driver map actually say anything about what happens next?

Every edge in ``config/swan.yaml`` is a claim ("when rates go up, utilities lag"). This
replays the driver states week by week and measures each category's return over the
following weeks, relative to the average category, so each claim gets a verdict:
supported, no evidence, contradicted, or too little data. It is the feedback loop for
the map itself; an edge that stays unsupported should be deleted.

Two sources are scored separately because their histories differ: market sensors go
back as far as the price history; news signals exist only since headlines were stored.
Weekly observations overlap, so the sample is discounted by the horizon length before
any verdict is given.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

import duckdb
import pandas as pd

from moi.swan.config import SwanConfig, get_swan_config
from moi.swan.state import SwanData, category_score, driver_states

MIN_EFFECTIVE = 6  # independent observations needed before an edge gets a verdict
T_SUPPORT = 1.5


@dataclass(frozen=True)
class EdgeResult:
    category: str
    driver: str
    sign: int
    source: str  # sensor | news
    weeks: int  # weekly readings where the driver was not flat
    effective: float  # weeks discounted for overlap
    aligned: float | None  # mean forward relative return in the direction the map claims
    t_stat: float | None
    verdict: str


@dataclass(frozen=True)
class GateResult:
    category: str
    blocked_weeks: int
    after_blocked: float | None  # mean forward relative return after a blocking reading
    other_weeks: int
    after_other: float | None


@dataclass
class Study:
    horizon_weeks: int
    start: date | None
    end: date | None
    weeks: int = 0
    news_start: date | None = None
    edges: list[EdgeResult] = field(default_factory=list)
    gates: list[GateResult] = field(default_factory=list)


def _verdict(
    values: pd.Series, horizon_weeks: int
) -> tuple[float, float | None, float | None, str]:
    effective = len(values) / horizon_weeks
    if values.empty:
        return 0.0, None, None, "too little data"
    mean = float(values.mean())
    if effective < MIN_EFFECTIVE:
        return effective, mean, None, "too little data"
    spread = float(values.std(ddof=1))
    if spread == 0:
        return effective, mean, None, "no evidence"
    t = mean / (spread / effective**0.5)
    verdict = (
        "supported" if t >= T_SUPPORT else ("contradicted" if t <= -T_SUPPORT else "no evidence")
    )
    return effective, mean, t, verdict


def run_study(
    con: duckdb.DuckDBPyConnection,
    cfg: SwanConfig | None = None,
    *,
    horizon_weeks: int = 8,
    data: SwanData | None = None,
) -> Study:
    cfg = cfg or get_swan_config()
    data = data or SwanData.load(con, cfg)
    proxies = [c.proxy for c in cfg.categories.values() if c.proxy in data.prices.columns]
    study = Study(horizon_weeks, None, None)
    if len(proxies) < 3:
        return study
    px = data.prices[sorted(set(proxies))].dropna(how="all").ffill()
    weekly = px.resample("W-FRI").last().dropna(how="all")
    forward = weekly.shift(-horizon_weeks) / weekly - 1
    relative = forward.sub(forward.mean(axis=1), axis=0)  # vs the average category
    # A year of prices is needed before the sensors that look back that far are valid.
    dates = [d for d in weekly.index[52:] if not relative.loc[d].isna().all()]
    if not dates:
        return study
    study.start, study.end, study.weeks = dates[0].date(), dates[-1].date(), len(dates)
    if not data.signals.empty:
        first_news = data.signals["published_at"].min() + timedelta(days=cfg.window_days)
        study.news_start = first_news.date()

    states = {d: driver_states(data, cfg, d.date()) for d in dates}
    rows = []
    for d, drivers in states.items():
        for key, st in drivers.items():
            rows.append((d, key, st.sensor_state or 0, st.news_state, st.state))
    frame = pd.DataFrame(rows, columns=["date", "driver", "sensor", "news", "combined"])

    for cat_key, cat in cfg.categories.items():
        if cat.proxy not in relative.columns:
            continue
        rel = relative[cat.proxy]
        for driver, sign in cat.exposures.items():
            sub = frame[frame["driver"] == driver].set_index("date")
            for source in ("sensor", "news"):
                active = sub[sub[source] != 0][source]
                if source == "news" and study.news_start is not None:
                    active = active[active.index >= pd.Timestamp(study.news_start)]
                aligned = (active * sign * rel.reindex(active.index)).dropna()
                if aligned.empty and source == "sensor" and cfg.drivers[driver].sensor is None:
                    continue
                effective, mean, t, verdict = _verdict(aligned, horizon_weeks)
                study.edges.append(
                    EdgeResult(
                        cat_key, driver, sign, source, len(aligned), effective, mean, t, verdict
                    )
                )
        scores = pd.Series({d: category_score(cat.exposures, states[d])[0] for d in dates})
        negative = (scores <= cfg.block_at).astype(int)
        blocked = negative.rolling(cfg.persist_weeks).sum() >= cfg.persist_weeks
        after_blocked = rel.reindex(scores.index)[blocked].dropna()
        after_other = rel.reindex(scores.index)[~blocked].dropna()
        study.gates.append(
            GateResult(
                cat_key,
                len(after_blocked),
                float(after_blocked.mean()) if len(after_blocked) else None,
                len(after_other),
                float(after_other.mean()) if len(after_other) else None,
            )
        )
    return study


def render_study(study: Study, cfg: SwanConfig | None = None) -> str:
    cfg = cfg or get_swan_config()
    if study.start is None:
        return "Driver-map study unavailable: not enough price history."
    h = study.horizon_weeks
    lines = [
        f"_Each edge of the driver map, scored on the category's return over the next "
        f"{h} weeks relative to the average category, {study.start} to {study.end} "
        f"({study.weeks} weekly readings; overlapping weeks are discounted). News "
        f"signals exist only from {study.news_start or 'n/a'}._",
        "",
        "| category | driver | claimed effect | source | readings | "
        "return in the claimed direction | verdict |",
        "|---|---|---|---|---|---|---|",
    ]
    order = {"contradicted": 0, "supported": 1, "no evidence": 2}
    judged = [e for e in study.edges if e.verdict in order]
    for e in sorted(judged, key=lambda e: (order[e.verdict], e.category, e.driver)):
        cat, drv = cfg.categories[e.category], cfg.drivers[e.driver]
        aligned = f"{e.aligned:+.1%}" if e.aligned is not None else "—"
        lines.append(
            f"| {cat.name} | {drv.name} | {'helps' if e.sign > 0 else 'hurts'} | {e.source} | "
            f"{e.weeks} | {aligned} | {e.verdict} |"
        )
    counts = summarize(study)
    lines += [
        "",
        f"**{counts.get('supported', 0)} supported, {counts.get('contradicted', 0)} "
        f"contradicted, {counts.get('no evidence', 0)} with no evidence either way, "
        f"{counts.get('too little data', 0)} with too little data to judge yet.**",
    ]
    gates = [g for g in study.gates if g.blocked_weeks]
    if gates:
        lines += [
            "",
            f"Had the gate been binding (category negative {cfg.persist_weeks}+ weeks):",
            "",
            "| category | blocked weeks | return after a block | return otherwise |",
            "|---|---|---|---|",
        ]
        for g in sorted(gates, key=lambda g: -g.blocked_weeks):
            after = f"{g.after_blocked:+.1%}" if g.after_blocked is not None else "—"
            other = f"{g.after_other:+.1%}" if g.after_other is not None else "—"
            lines.append(
                f"| {cfg.categories[g.category].name} | {g.blocked_weeks} | {after} | {other} |"
            )
    return "\n".join(lines)


def summarize(study: Study) -> dict[str, int]:
    counts: dict[str, int] = {}
    for e in study.edges:
        counts[e.verdict] = counts.get(e.verdict, 0) + 1
    return counts
