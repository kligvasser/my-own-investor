"""The desk's plan for the week (``proposals.json``) and the brief's contract with it.

The plan is a full target book: one entry per ticker the desk decides on, each with a
target weight (fraction of the account), the reasoning, and a claim the ledger can
score later ("XLE beats SPY over 30 days"). ``brief.json``, written with the brief,
lists the tickers the desk must decide on and the ones it may trade at all, so a plan
can be checked before it is submitted (``moi desk check``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from moi.learn.ledger import Claim
from moi.learn.mistakes import Lesson, parse_lessons

PROPOSALS = "proposals.json"
BRIEF_JSON = "brief.json"
CONFIDENCE = ("strong", "moderate", "weak")
DIRECTIONS = {"beat": 1, "lag": -1}
MIN_HORIZON, MAX_HORIZON = 7, 365
DESK_SOURCE = "desk"  # the ledger source the desk's calls are scored under


class DeskError(ValueError):
    """The plan cannot be used as written. The message says what to fix."""


@dataclass(frozen=True)
class DeskClaim:
    benchmark: str
    direction: int  # +1 the ticker beats the benchmark, -1 it lags
    horizon_days: int


@dataclass(frozen=True)
class DeskEntry:
    ticker: str
    target_weight: float
    thesis: str
    bear_case: str
    confidence: str
    claim: DeskClaim | None


@dataclass
class DeskBook:
    summary: str
    analysis: str
    review: str
    entries: list[DeskEntry]
    holdings_review: dict[str, str] = field(default_factory=dict)
    model: str | None = None  # filled in by whoever ran it, for the report
    lessons: list[Lesson] = field(default_factory=list)  # new or updated this week

    def weights(self) -> dict[str, float]:
        return {e.ticker: e.target_weight for e in self.entries}

    def entry(self, ticker: str) -> DeskEntry | None:
        return next((e for e in self.entries if e.ticker == ticker), None)


def _text(raw: dict[str, Any], key: str, errors: list[str], *, where: str = "") -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{where}{key}: a non-empty string is required")
        return ""
    return value.strip()


def _claim(raw: Any, where: str, errors: list[str]) -> DeskClaim | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        errors.append(f"{where}claim: an object {{benchmark, direction, horizon_days}} or null")
        return None
    bench = str(raw.get("benchmark", "")).strip().upper()
    direction = DIRECTIONS.get(str(raw.get("direction", "")).strip().lower())
    horizon = raw.get("horizon_days")
    if not bench:
        errors.append(f"{where}claim.benchmark: a ticker is required (SPY, BIL, SMH, ...)")
    if direction is None:
        errors.append(f"{where}claim.direction: 'beat' or 'lag'")
    if not isinstance(horizon, int) or not MIN_HORIZON <= horizon <= MAX_HORIZON:
        errors.append(f"{where}claim.horizon_days: a whole number of days, 7 to 365")
    if not bench or direction is None or not isinstance(horizon, int):
        return None
    return DeskClaim(benchmark=bench, direction=direction, horizon_days=horizon)


def parse_book(raw: Any) -> DeskBook:
    """Validate a decoded ``proposals.json``. Raises DeskError listing every problem."""
    if not isinstance(raw, dict):
        raise DeskError("proposals.json must hold one JSON object")
    errors: list[str] = []
    summary = _text(raw, "summary", errors)
    analysis = _text(raw, "analysis", errors)
    review = _text(raw, "review", errors)
    entries: list[DeskEntry] = []
    positions = raw.get("positions")
    if not isinstance(positions, list) or not positions:
        errors.append("positions: a non-empty list is required")
        positions = []
    seen: set[str] = set()
    for i, item in enumerate(positions):
        where = f"positions[{i}]."
        if not isinstance(item, dict):
            errors.append(f"positions[{i}]: an object is required")
            continue
        ticker = str(item.get("ticker", "")).strip().upper()
        where = f"positions[{i}] ({ticker or '?'})."
        if not ticker:
            errors.append(f"{where}ticker: required")
        elif ticker in seen:
            errors.append(f"{where}ticker: listed twice")
        seen.add(ticker)
        weight = item.get("target_weight")
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            errors.append(f"{where}target_weight: a number (fraction of the account, 0 to 1)")
            weight = 0.0
        elif not 0.0 <= float(weight) <= 1.0:
            errors.append(f"{where}target_weight: {weight} is outside 0 to 1 (0.05 means 5%)")
        confidence = str(item.get("confidence", "")).strip().lower()
        if confidence not in CONFIDENCE:
            errors.append(f"{where}confidence: one of {', '.join(CONFIDENCE)}")
        entries.append(
            DeskEntry(
                ticker=ticker,
                target_weight=float(weight),
                thesis=_text(item, "thesis", errors, where=where),
                bear_case=_text(item, "bear_case", errors, where=where),
                confidence=confidence,
                claim=_claim(item.get("claim"), where, errors),
            )
        )
    total = sum(e.target_weight for e in entries)
    if total > 1.0 + 1e-6:
        errors.append(f"positions: target weights add up to {total:.1%}, more than the account")
    review_raw = raw.get("holdings_review") or {}
    if not isinstance(review_raw, dict):
        errors.append("holdings_review: an object mapping ticker to a one-line verdict")
        review_raw = {}
    lessons = parse_lessons(raw.get("lessons"), errors)
    if errors:
        raise DeskError("proposals.json has problems:\n- " + "\n- ".join(errors))
    return DeskBook(
        summary=summary,
        analysis=analysis,
        review=review,
        entries=entries,
        holdings_review={str(k).upper(): str(v) for k, v in review_raw.items()},
        model=_model(raw.get("model")),
        lessons=lessons,
    )


def _model(raw: Any) -> str | None:
    """The model an interactive run names itself as (the scheduled run fills it in)."""
    if not isinstance(raw, str):
        return None
    name = "".join(c for c in raw.strip() if c.isalnum() or c in "-._ ")[:60]
    return name or None


def load_book(folder: Path) -> DeskBook:
    path = folder / PROPOSALS
    if not path.exists():
        raise DeskError(f"no {PROPOSALS} in {folder}: the desk did not finish its plan")
    try:
        raw = json.loads(path.read_text())
    except ValueError as exc:
        raise DeskError(f"{PROPOSALS} is not valid JSON: {exc}") from exc
    return parse_book(raw)


@dataclass(frozen=True)
class BriefContract:
    """What the brief told the desk: what it must decide on and what it may trade."""

    week: str
    required: list[str]  # held positions and every ticker the rules act on
    stocks: list[str]  # universe stocks moi may trade
    etfs: list[str]  # tradable ETFs moi may trade
    benchmarks: list[str]  # tickers with prices a claim may be measured against

    def to_json(self) -> str:
        return json.dumps(self.__dict__, indent=1)

    @classmethod
    def load(cls, folder: Path) -> BriefContract:
        raw = json.loads((folder / BRIEF_JSON).read_text())
        return cls(**{k: raw[k] for k in ("week", "required", "stocks", "etfs", "benchmarks")})


def check_against(book: DeskBook, contract: BriefContract) -> list[str]:
    """Problems that make the plan disagree with the brief; empty when it is complete."""
    problems: list[str] = []
    tradable = set(contract.stocks) | set(contract.etfs)
    for e in book.entries:
        if e.ticker not in tradable:
            problems.append(
                f"{e.ticker}: moi cannot trade it (not a universe stock or tradable ETF)"
            )
        if e.claim and e.claim.benchmark not in contract.benchmarks:
            problems.append(f"{e.ticker}: claim benchmark {e.claim.benchmark} has no prices")
        if e.claim and e.claim.benchmark == e.ticker:
            problems.append(f"{e.ticker}: a claim needs a benchmark other than the ticker")
    missing = sorted(set(contract.required) - {e.ticker for e in book.entries})
    if missing:
        problems.append(
            "no decision for " + ", ".join(missing) + " (every holding and every ticker the "
            "rules act on needs an entry; target_weight = current weight to hold)"
        )
    return problems


def sanitize(book: DeskBook) -> DeskBook:
    """Strip anything secret-shaped from what the desk wrote before it is stored or sent.

    The desk reads outside text; if something it read talked it into quoting a key, the
    key must still not reach the report, the queue or the phone.
    """
    from moi.report.notify import redact

    return DeskBook(
        summary=redact(book.summary),
        analysis=redact(book.analysis),
        review=redact(book.review),
        entries=[
            DeskEntry(
                ticker=e.ticker,
                target_weight=e.target_weight,
                thesis=redact(e.thesis),
                bear_case=redact(e.bear_case),
                confidence=e.confidence,
                claim=e.claim,
            )
            for e in book.entries
        ],
        holdings_review={t: redact(v) for t, v in book.holdings_review.items()},
        model=book.model,
        lessons=[
            replace(
                item,
                title=redact(item.title),
                what=redact(item.what),
                cause=redact(item.cause),
                change=redact(item.change),
            )
            for item in book.lessons
        ],
    )


def desk_claims(book: DeskBook) -> list[Claim]:
    """The desk's calls as ledger claims, scored when due like every rule's."""
    return [
        Claim(
            source=DESK_SOURCE,
            subject=e.ticker,
            benchmark=e.claim.benchmark,
            direction=e.claim.direction,
            horizon_days=e.claim.horizon_days,
            text=e.thesis[:300],
            confidence=e.confidence,
        )
        for e in book.entries
        if e.claim is not None and e.claim.benchmark != e.ticker
    ]


def render_desk(book: DeskBook | None, undecided: list[str], note: str | None) -> str:
    """The report's desk section: the analysis, the review of past calls, and what the
    rules changed or the desk left undecided."""
    lines: list[str] = []
    if book is None:
        lines += [
            "**The desk did not produce a plan this week; the queue is the rules' plan.**",
            "",
            f"_{note}_" if note else "",
        ]
        return "\n".join(lines).strip()
    if book.model:
        lines += [f"_Desk run on {book.model}._", ""]
    lines += [book.analysis, "", "### What worked, what did not, and why", "", book.review, ""]
    if undecided:
        lines += [
            f"_No desk decision for {', '.join(undecided)}: the rules' plan applies to them._",
            "",
        ]
    if note:
        lines += [f"_Note: {note}_", ""]
    return "\n".join(lines).strip()
