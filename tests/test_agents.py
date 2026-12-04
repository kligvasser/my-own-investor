"""Model calls are text in, text out: no tools, no inherited permissions."""

from __future__ import annotations

from typing import Any

import pytest

from moi.orchestrator import agents


@pytest.mark.parametrize("call", ["narrative", "extraction"])
def test_model_calls_get_no_tools_and_no_user_settings(
    call: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prompts carry headlines and social posts. ``allowed_tools=[]`` alone would leave
    the model the full built-in toolset and the user's pre-approved shell commands."""
    import claude_agent_sdk

    seen: list[Any] = []

    async def fake_query(*, prompt: str, options: Any) -> Any:
        seen.append(options)
        return
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    if call == "narrative":
        agents.ask("macro", "bundle")
    else:
        agents.ask_json("system", ["prompt"], {"type": "object"}, model="any")
    (options,) = seen
    assert options.tools == []
    assert options.allowed_tools == []
    assert options.setting_sources == []
