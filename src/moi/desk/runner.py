"""Run the desk headless (the Sunday sitting): Claude Code through the Agent SDK.

It runs on the owner's Claude login, with the model and effort from ``desk`` in the
settings. What it may do:

* Shell (Python, ``moi desk sql``) inside the sandbox: no network at all (internet,
  TWS, Telegram), writes only inside the week's folder.
* Read files in the project, except secrets.
* Write and edit files only under ``data/desk`` (the week's folder and the notebook).

It has no command that touches orders, approvals or arming, and the database is
opened read-only. It writes ``proposals.json``; the caller validates it and runs it
through the rules.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import anyio

from moi.config import ROOT, get_settings
from moi.desk import DESK_DIR, NOTEBOOK
from moi.desk.book import PROPOSALS
from moi.logging import get_logger

log = get_logger(__name__)

INSTRUCTIONS = Path(__file__).with_name("instructions.md")
RUN_FILE = "desk_run.json"
TRANSCRIPT = "transcript.md"
SECRET_NAMES = (".env", "ARMED", "credentials", "id_rsa", "id_ed25519", ".netrc")
READ_ROOTS = (ROOT, DESK_DIR)


@dataclass
class DeskRun:
    ok: bool
    model: str | None = None
    cost_usd: float | None = None
    turns: int | None = None
    seconds: float | None = None
    error: str | None = None
    started_at: str = ""


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _is_secret(path: Path) -> bool:
    return any(part.startswith(SECRET_NAMES) for part in path.parts)


def allow_tool(tool: str, args: dict[str, Any], folder: Path) -> str | None:
    """Why a tool call is refused, or None to allow it. Shell runs in the sandbox."""
    raw = args.get("file_path") or args.get("path") or args.get("notebook_path")
    path = Path(str(raw)).expanduser() if raw else None
    if path is not None and not path.is_absolute():
        path = folder / path
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        if path is None or not _inside(path, DESK_DIR):
            return f"writes are allowed only under {DESK_DIR}"
        return None
    if tool in ("Read", "Glob", "Grep"):
        if path is None:
            return None  # Glob/Grep without a path search the working folder
        if _is_secret(path):
            return "secret files are not readable"
        if not any(_inside(path, root) for root in READ_ROOTS):
            return "reads are allowed only inside the project"
        return None
    if tool == "Bash":
        return None  # sandboxed: no network, writes only in the week's folder
    return f"{tool} is not available to the desk"


def _prompt(folder: Path) -> str:
    return (
        "Run this week's desk in HEADLESS mode.\n"
        f"- Week folder (your working directory): {folder}\n"
        f"- Brief: {folder / 'brief.md'} (read it first)\n"
        f"- Notebook: {NOTEBOOK}\n"
        f"- Write the plan to {folder / PROPOSALS}, then run `{_moi()} desk check` and fix "
        "whatever it reports until it passes.\n"
        "- Do NOT run `moi desk prepare` or `moi desk submit`: the scheduler prepared the "
        "brief and submits your plan after you finish.\n"
        "- The shell has no network. Python with pandas, numpy, scipy and duckdb is at "
        f"{_python()}; `moi` is at {_moi()}."
    )


def _python() -> str:
    import sys

    return sys.executable


def _moi() -> str:
    return str(Path(_python()).with_name("moi"))


async def _run(folder: Path, transcript: list[str]) -> DeskRun:
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        PermissionResultAllow,
        PermissionResultDeny,
        ResultMessage,
        TextBlock,
        ToolUseBlock,
        query,
    )

    s = get_settings().desk

    async def guard(tool: str, args: dict[str, Any], _ctx: Any) -> Any:
        reason = allow_tool(tool, args, folder)
        if reason:
            transcript.append(f"> refused {tool}: {reason}")
            return PermissionResultDeny(message=reason)
        return PermissionResultAllow()

    options = ClaudeAgentOptions(
        system_prompt={
            "type": "preset",
            "preset": "claude_code",
            "append": INSTRUCTIONS.read_text(),
        },
        model=s.model,
        fallback_model=s.fallback_model,
        effort=s.effort,
        max_budget_usd=s.max_budget_usd,
        max_turns=s.max_turns,
        cwd=str(folder),
        add_dirs=[str(ROOT), str(DESK_DIR)],
        setting_sources=[],  # nothing from the owner's own Claude settings
        tools=["Bash", "Read", "Write", "Edit", "Glob", "Grep"],
        allowed_tools=[],  # every call goes through the guard (Bash: the sandbox)
        can_use_tool=guard,
        sandbox={
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": [], "allowLocalBinding": False},
        },
        env={"MOI_LOG_LEVEL": "WARNING"},
    )
    run = DeskRun(ok=False, started_at=datetime.now().isoformat(timespec="seconds"))

    async def prompts() -> Any:
        yield {"type": "user", "message": {"role": "user", "content": _prompt(folder)}}

    with anyio.fail_after(s.timeout_minutes * 60):
        async for message in query(prompt=prompts(), options=options):
            if isinstance(message, AssistantMessage):
                run.model = message.model
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        transcript.append(block.text.strip())
                    elif isinstance(block, ToolUseBlock):
                        detail = block.input.get("command") or block.input.get("file_path") or ""
                        transcript.append(f"> {block.name}: {str(detail)[:300]}")
            elif isinstance(message, ResultMessage):
                run.cost_usd = message.total_cost_usd
                run.turns = message.num_turns
                run.ok = not message.is_error
                if message.is_error:
                    run.error = f"{message.subtype}: {(message.result or '')[:300]}"
    return run


def run_desk(folder: Path) -> DeskRun:
    """Run the agent on a prepared week folder. Never raises; the outcome is recorded."""
    s = get_settings().desk
    transcript: list[str] = []
    started = datetime.now()
    try:
        run = anyio.run(_run, folder, transcript)
    except TimeoutError:
        run = DeskRun(ok=False, error=f"timed out after {s.timeout_minutes} minutes")
    except Exception as exc:  # the scheduled sitting falls back to the rules
        run = DeskRun(ok=False, error=f"{type(exc).__name__}: {str(exc)[:300]}")
    run.seconds = (datetime.now() - started).total_seconds()
    run.started_at = run.started_at or started.isoformat(timespec="seconds")
    if run.ok and not (folder / PROPOSALS).exists():
        run.ok, run.error = False, "finished without writing proposals.json"
    (folder / TRANSCRIPT).write_text("\n\n".join(transcript) + "\n")
    history = []
    path = folder / RUN_FILE
    if path.exists():
        try:
            history = json.loads(path.read_text())
        except ValueError:
            history = []
    path.write_text(json.dumps([*history, asdict(run)], indent=1))
    log.info("desk_run", ok=run.ok, model=run.model, cost=run.cost_usd, error=run.error)
    return run


def attempts(folder: Path) -> int:
    path = folder / RUN_FILE
    try:
        return len(json.loads(path.read_text()))
    except (OSError, ValueError):
        return 0
