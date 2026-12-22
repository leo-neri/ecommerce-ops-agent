"""The agent loop: Claude reads the catalog, decides, and proposes fixes.

This is a manual tool-use loop on the Messages API (not a hosted agent) on
purpose: every write goes through a human approval step that lives outside the
model's reach, and every tool call is logged.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from .tools import TOOL_DEFINITIONS, ToolContext, ToolError, execute

log = logging.getLogger("ops_agent")

MODEL = "claude-opus-5-6"
MAX_TURNS = 25

SYSTEM_PROMPT = """\
You are the daily operations analyst for a small online grocery store.

Every run, you:
1. Call run_checks to see what is wrong in the catalog today.
2. Look deeper with query_sql when a finding needs context (sales pace, competitor
   prices, cost). Never guess a number you can query.
3. For each problem, pick the smallest fix that solves it:
   - a promotion on a product with no stock: propose ending it, and create a
     restock follow-up for the owner;
   - a promotion that pushes margin below the floor: propose ending it;
   - a regular price far above the market: propose a new price that stays at or
     above the minimum margin;
   - stock that runs out in a few days: create a restock follow-up;
   - an overdue follow-up: mention it in the report so the owner is chased.
4. Finish with a short report: one line per problem, what you proposed, and the
   numbers behind it.

You cannot change the catalog yourself. Your proposals wait for a person to
approve them, so explain each one in a way a busy category manager can accept or
reject in a few seconds. Today is {today}.
"""


class MessagesClient(Protocol):
    """The slice of `anthropic.Anthropic().beta.messages` the loop needs."""

    def create(self, **kwargs: Any) -> Any: ...


@dataclass
class RunResult:
    report: str
    tool_calls: list[dict] = field(default_factory=list)
    turns: int = 0
    stop_reason: str = ""


def _block_to_param(block: Any) -> dict:
    """Turn a response content block back into a request param, unchanged."""
    if hasattr(block, "model_dump"):
        return block.model_dump(exclude_none=True)
    return dict(block)


def run(
    db_path: Path,
    client: MessagesClient,
    today: date | None = None,
    task: str = "Run today's catalog review.",
    effort: str = "medium",
) -> RunResult:
    today = today or date.today()
    ctx = ToolContext(db_path=Path(db_path), today=today)
    messages: list[dict] = [{"role": "user", "content": task}]
    result = RunResult(report="")

    for turn in range(1, MAX_TURNS + 1):
        result.turns = turn
        response = client.create(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM_PROMPT.format(today=today.isoformat()),
            thinking={"type": "adaptive"},
            output_config={"effort": effort},
            tools=TOOL_DEFINITIONS,
            tool_choice={"type": "auto"},
            messages=messages,
            # If the main model declines a request, the API retries it on a
            # fallback model instead of returning a refusal.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        stop = response.stop_reason
        result.stop_reason = stop

        if stop == "schema_enforcement_failed":
            # Arguments did not match a strict schema. Run none of them; ask again.
            log.warning("schema enforcement failed on turn %s, retrying", turn)
            continue

        # Keep the full assistant turn (thinking blocks included) in history.
        messages.append({"role": "assistant",
                         "content": [_block_to_param(b) for b in response.content]})

        if stop == "pause_turn":
            continue
        if stop in ("end_turn", "stop_sequence"):
            result.report = "\n".join(
                b.text for b in response.content if getattr(b, "type", "") == "text").strip()
            return result
        if stop == "refusal":
            raise RuntimeError("The model declined this request.")
        if stop != "tool_use":
            raise RuntimeError(f"Unexpected stop_reason: {stop}")

        tool_results = []
        for block in response.content:
            if getattr(block, "type", "") != "tool_use":
                continue
            entry = {"tool": block.name, "input": block.input}
            try:
                output = execute(block.name, block.input, ctx)
                content, is_error = json.dumps(output, default=str), False
            except ToolError as exc:
                content, is_error = str(exc), True
            entry["is_error"] = is_error
            result.tool_calls.append(entry)
            log.info("tool %s %s -> %s", block.name, json.dumps(block.input),
                     "error" if is_error else "ok")
            tool_results.append({"type": "tool_result", "tool_use_id": block.id,
                                 "content": content, "is_error": is_error})
        messages.append({"role": "user", "content": tool_results})

    raise RuntimeError(f"Stopped after {MAX_TURNS} turns without a final report.")
