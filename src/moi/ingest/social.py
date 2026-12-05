"""Community/social sentiment collector (last30days research engine).

Shells out to a pinned checkout of `mvanhorn/last30days-skill` once per ticker and
stores its versioned agent-JSON export: ranked, engagement-scored evidence from
Reddit, Hacker News, StockTwits, GitHub, Polymarket and friends over a trailing
30-day window. The engine runs keyless by default; per-source outcomes are stored
alongside the items so digests never mistake a failed source for "no discussion".

The engine is an external tool (minutes per ticker) — the collector sweeps only
current holdings plus the top-scored candidates, and skips tickers refreshed
within the cadence window, so the nightly run stays cheap.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

from moi.config import get_settings
from moi.logging import get_logger
from moi.runlog import track_run
from moi.universe import candidate_tickers

log = get_logger(__name__)

# Engine source_status values that mean "coverage is genuinely complete".
# Everything else (auth-failed, unreachable, timeout, partial, ...) is a gap.
CLEAN_STATUSES = {"ok", "no-results", "skipped-unconfigured"}
# Sources whose items are not people discussing the stock (job-board pages).
NOT_DISCUSSION = {"jobs"}


def configured_social_sources() -> set[str]:
    """The sources the collector asks the engine for; empty means all of them."""
    raw = get_settings().social.sources
    return {s.strip() for s in raw.split(",") if s.strip()}


def report_source_health(statuses: list[dict[str, str]]) -> None:
    """A source that failed for every ticker in a run is down, not unlucky: report it
    (after two runs in a row), and report it again once it works. Never raises."""
    if not statuses:
        return
    from moi.schedule import health

    sources = {s for status in statuses for s in status}
    results = {}
    for source in sorted(sources):
        seen = [status[source] for status in statuses if source in status]
        down = all(st not in CLEAN_STATUSES for st in seen)
        results[f"social source {source}"] = (
            down,
            f"failed for all {len(seen)} tickers ({seen[-1]}); the community section is missing it",
        )
    health.report_many(results, group="collect", threshold=2)


@dataclass(frozen=True)
class SocialItem:
    id: str
    ticker: str
    source: str
    title: str
    url: str | None
    published_at: datetime | None
    summary: str | None
    engagement: str  # JSON text of native counters
    relevance_score: float | None
    cluster_title: str | None


def engine_script(engine_dir: Path) -> Path | None:
    """Path to the engine entrypoint inside a last30days checkout, or None if absent."""
    script = engine_dir / "skills" / "last30days" / "scripts" / "last30days.py"
    return script if script.exists() else None


def engine_install_hint(engine_dir: Path) -> str:
    return (
        f"last30days engine not found at {engine_dir} — install a pinned checkout with:\n"
        f"  git clone --branch v3.19.0 --depth 1 "
        f"https://github.com/mvanhorn/last30days-skill {engine_dir}\n"
        "or point social.engine_dir (config/settings.yaml) at an existing checkout."
    )


def social_topic(ticker: str, name: str | None) -> str:
    """Research topic for a ticker — company name keeps entity resolution unambiguous."""
    return f"{name} {ticker} stock" if name else f"{ticker} stock"


def _parse_ts(raw: object) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def parse_export(
    payload: dict[str, Any], *, ticker: str
) -> tuple[list[SocialItem], dict[str, str], int | None]:
    """Agent-JSON export (schema 1.x) → (items, source_status, window_days).

    Raises ValueError on an incompatible schema_version — better to skip a run than
    to silently store misparsed evidence.
    """
    version = str(payload.get("schema_version", ""))
    if not version.startswith("1."):
        raise ValueError(f"unsupported agent export schema_version: {version!r}")

    clusters = payload.get("clusters") or []
    items: list[SocialItem] = []
    for r in payload.get("results") or []:
        title = str(r.get("title") or "").strip()
        if not title:
            continue
        url = str(r.get("url") or "").strip() or None
        cluster_title = None
        ci = r.get("cluster")
        if isinstance(ci, int) and 0 <= ci < len(clusters):
            cluster_title = clusters[ci].get("title")
        score = r.get("relevance_score")
        items.append(
            SocialItem(
                id=hashlib.sha1(f"{ticker}|{url or title}".encode()).hexdigest()[:16],
                ticker=ticker,
                source=str(r.get("source") or "unknown"),
                title=title[:500],
                url=url,
                published_at=_parse_ts(r.get("published_at")),
                summary=str(r.get("summary") or "")[:1000] or None,
                engagement=json.dumps(r.get("engagement") or {}),
                relevance_score=float(score) if isinstance(score, (int, float)) else None,
                cluster_title=cluster_title,
            )
        )
    status = {str(k): str(v) for k, v in (payload.get("source_status") or {}).items()}
    window = payload.get("window_days")
    return items, status, int(window) if isinstance(window, int) else None


def run_engine(script: Path, topic: str, *, timeout: int, sources: str = "") -> dict[str, Any]:
    """One engine research run → parsed agent-JSON export. Raises on failure/timeout."""
    with tempfile.TemporaryDirectory(prefix="moi-social-") as tmp:
        out_path = Path(tmp) / "export.json"
        cmd = [
            sys.executable,
            str(script),
            topic,
            "--emit=json",
            "--no-browser-cookies",  # headless: never touch browser cookie stores
            "--output",
            str(out_path),
        ]
        if sources:
            cmd += ["--search", sources]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"engine exit {proc.returncode}: {proc.stderr.strip()[-300:]}")
        if not out_path.exists():
            raise RuntimeError("engine wrote no output file")
        payload = json.loads(out_path.read_text())
        if not isinstance(payload, dict):
            raise RuntimeError("engine output is not a JSON object")
        return payload


def select_tickers(con: duckdb.DuckDBPyConnection, *, top_n: int, cap: int) -> list[str]:
    """Holdings first, then the top-scored candidates; universe fallback on a fresh DB."""
    held = [
        t
        for (t,) in con.execute(
            """
            SELECT DISTINCT p.ticker
            FROM portfolio_snapshots p
            JOIN universe u ON u.ticker = p.ticker AND u.active AND NOT u.is_benchmark
            WHERE p.taken_at = (SELECT max(taken_at) FROM portfolio_snapshots)
            """
        ).fetchall()
    ]
    ranked: list[str] = []
    target: list[str] = []
    try:
        from moi.ml.composite import latest_scores
        from moi.ml.portfolio import build_portfolio

        df = latest_scores(con)
        ranked = [str(t) for t in df["ticker"].head(top_n)]
        # Sector caps can promote names into the target that raw scores would miss —
        # the advised set is what the digest will be asked about, so sweep it too.
        target = [p.ticker for p in build_portfolio(con, top_n=top_n, ranked=df).positions]
    except Exception as exc:  # fresh DB without features yet
        log.warning("social_scores_unavailable", error=str(exc)[:120])
    chosen = list(dict.fromkeys([*held, *target, *ranked]))
    if not chosen:
        chosen = candidate_tickers()
    return chosen[:cap]


def stale_tickers(
    con: duckdb.DuckDBPyConnection, tickers: list[str], *, cadence_days: int
) -> list[str]:
    """Drop tickers with a successful run inside the cadence window."""
    last = dict(
        con.execute(
            "SELECT ticker, max(run_at) FROM social_runs WHERE ok GROUP BY ticker"
        ).fetchall()
    )
    cutoff = datetime.now() - timedelta(days=cadence_days)
    return [t for t in tickers if last.get(t) is None or last[t] < cutoff]


def upsert_items(con: duckdb.DuckDBPyConnection, items: list[SocialItem]) -> int:
    if not items:
        return 0
    now = datetime.now()
    con.executemany(
        """
        INSERT INTO social_signals
            (id, ticker, source, title, url, published_at, summary,
             engagement, relevance_score, cluster_title, collected_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (id) DO UPDATE SET
            engagement = excluded.engagement,
            relevance_score = excluded.relevance_score,
            cluster_title = excluded.cluster_title,
            summary = excluded.summary,
            published_at = coalesce(excluded.published_at, social_signals.published_at),
            collected_at = excluded.collected_at
        """,
        [
            (
                i.id,
                i.ticker,
                i.source,
                i.title,
                i.url,
                i.published_at,
                i.summary,
                i.engagement,
                i.relevance_score,
                i.cluster_title,
                now,
            )
            for i in items
        ],
    )
    return len(items)


def record_run(
    con: duckdb.DuckDBPyConnection,
    ticker: str,
    *,
    window_days: int | None,
    source_status: dict[str, str],
    results: int,
    ok: bool,
) -> None:
    con.execute(
        "INSERT OR REPLACE INTO social_runs "
        "(ticker, run_at, window_days, source_status, results, ok) VALUES (?, ?, ?, ?, ?, ?)",
        [ticker, datetime.now(), window_days, json.dumps(source_status), results, ok],
    )


def collect_social(
    con: duckdb.DuckDBPyConnection,
    tickers: list[str] | None = None,
    *,
    force: bool = False,
) -> int:
    """Sweep community sentiment for holdings + top candidates. Returns items written."""
    settings = get_settings().social
    if not settings.enabled:
        log.info("social_disabled")
        return 0
    script = engine_script(settings.engine_dir)
    if script is None:
        # Optional external tool: a missing engine downgrades the signal, it must not
        # fail the nightly collect run.
        log.warning("social_engine_missing", hint=engine_install_hint(settings.engine_dir))
        return 0

    names = dict(con.execute("SELECT ticker, name FROM universe").fetchall())
    chosen = tickers or select_tickers(con, top_n=settings.top_n, cap=settings.max_tickers)
    if not force:
        chosen = stale_tickers(con, chosen, cadence_days=settings.cadence_days)
    if not chosen:
        log.info("social_all_fresh")
        return 0

    total = 0
    statuses: list[dict[str, str]] = []
    with track_run(con, job="collect.social") as run:
        for ticker in chosen:
            topic = social_topic(ticker, names.get(ticker))
            try:
                payload = run_engine(
                    script,
                    topic,
                    timeout=settings.per_ticker_timeout,
                    sources=settings.sources,
                )
                items, status, window = parse_export(payload, ticker=ticker)
                total += upsert_items(con, items)
                statuses.append(status)
                record_run(
                    con,
                    ticker,
                    window_days=window,
                    source_status=status,
                    results=len(items),
                    ok=True,
                )
                gaps = sorted(s for s, st in status.items() if st not in CLEAN_STATUSES)
                log.info("social_collected", ticker=ticker, items=len(items), gaps=gaps)
            except Exception as exc:
                run.add_failures()
                record_run(con, ticker, window_days=None, source_status={}, results=0, ok=False)
                log.warning("social_ticker_failed", ticker=ticker, error=str(exc)[:200])
        run.add_rows(total)
        run.detail = f"tickers={len(chosen)}"
    report_source_health(statuses)
    # Items age out of every digest window long before this; keep the table bounded.
    con.execute(
        "DELETE FROM social_signals WHERE collected_at < ?",
        [datetime.now() - timedelta(days=120)],
    )
    return total
