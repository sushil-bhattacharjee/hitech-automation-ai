"""What an agent run is made of: its steps, its result, the Stop button, and where a run is right now.
The agent itself is the LangGraph graph in agent_graph.py (1.93.0: the older loop that was here is gone)."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Optional

log = logging.getLogger("agent")


# Max ReAct iterations. Each iteration = one LLM call + zero-or-more tool calls.
# Anthropic Sonnet typically converges in 2-4 iterations; gpt-oss:20b can take 4-6.
# A runaway agent loop is expensive on Claude (input tokens grow each turn).
DEFAULT_MAX_ITERATIONS = 8


# v1.8.0 — Run cancellation registry.
# When the user clicks Stop in the UI, the cancel endpoint adds the run_id
# to this set. The agent loop checks it at every iteration boundary and at
# tool-call boundaries; if present, it exits cleanly with stopped_reason="cancelled".
# Cleared automatically when the run finishes (success or otherwise).
_CANCELLED_RUNS: set[str] = set()

def request_cancel(run_id: str) -> bool:
    """Mark a run as cancelled. Returns True if the run_id was previously valid."""
    if not run_id:
        return False
    _CANCELLED_RUNS.add(run_id)
    log.info("agent: cancel requested for run_id=%s", run_id)
    return True

def is_cancelled(run_id: str) -> bool:
    return bool(run_id) and run_id in _CANCELLED_RUNS

def _clear_cancel(run_id: str) -> None:
    _CANCELLED_RUNS.discard(run_id)


# 1.93.0 — where a run is right now, for the line under the question in AI Chat (GET /api/agent/progress/<run_id>).
_PROGRESS: dict[str, dict] = {}

def set_progress(run_id: str, **what) -> None:
    _PROGRESS[run_id] = {**_PROGRESS.get(run_id, {}), **what, "since": time.monotonic()}

def clear_progress(run_id: str) -> None:
    _PROGRESS.pop(run_id, None)

def progress(run_id: str) -> dict:
    p = _PROGRESS.get(run_id)
    if p is None:
        return {"running": False}
    return {"running": True, **{k: v for k, v in p.items() if k != "since"}, "seconds": round(time.monotonic() - p["since"], 1)}


@dataclass
class AgentStep:
    """One step in the agent's reasoning trace, sent to the UI."""
    kind: str                              # "llm_text" | "tool_call" | "tool_result" | "final"
    iteration: int
    text: Optional[str] = None             # for llm_text and final
    tool_name: Optional[str] = None        # for tool_call and tool_result
    tool_args: Optional[dict] = None       # for tool_call
    tool_result: Optional[str] = None      # for tool_result
    is_error: bool = False                 # for tool_result
    # Per-iteration cost / tokens (rolled into total at the end too)
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cost_usd: Optional[float] = None
    model: Optional[str] = None
    # v1.6.0: per-iteration / per-step timing
    elapsed_seconds: Optional[float] = None  # how long this step took


@dataclass
class AgentResult:
    final_answer: str
    trace: list[AgentStep] = field(default_factory=list)
    iterations: int = 0
    stopped_reason: str = "completed"      # "completed" | "max_iterations" | "error" | "awaiting_approval" | "cancelled"
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cost_usd: float = 0.0
    # 1.93.0 — one entry for each call of the model: iteration, tokens_in, tokens_out, seconds, cost_usd, tokens_per_sec, exact
    model_calls: list[dict] = field(default_factory=list)
    # v1.4.0 — populated when stopped_reason == "awaiting_approval"
    run_id: Optional[str] = None
    pending_proposal: Optional[dict] = None


# ----------------------------------------------------------------- #
# JSON serialization for the API response
# ----------------------------------------------------------------- #

def step_to_dict(s: AgentStep) -> dict:
    d = asdict(s)
    return {k: v for k, v in d.items() if v is not None or k in ("text", "tool_result")}


def result_to_dict(r: AgentResult) -> dict:
    out = {
        "final_answer": r.final_answer,
        "trace": [step_to_dict(s) for s in r.trace],
        "iterations": r.iterations,
        "stopped_reason": r.stopped_reason,
        "total_input_tokens": r.total_input_tokens,
        "total_output_tokens": r.total_output_tokens,
        "total_cost_usd": r.total_cost_usd,
        "model_calls": r.model_calls,
    }
    if r.run_id:
        out["run_id"] = r.run_id
    if r.pending_proposal:
        out["pending_proposal"] = r.pending_proposal
    return out


# ----------------------------------------------------------------- #
# v1.4.0 — approval-pause helpers
# ----------------------------------------------------------------- #

def _extract_approval_pending(tool_output: str) -> Optional[dict]:
    """If the tool output is a JSON string carrying the approval marker, parse and return it."""
    if not tool_output or not tool_output.lstrip().startswith("{"):
        return None
    try:
        parsed = json.loads(tool_output)
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(parsed, dict) and parsed.get("_approval_pending"):
        return parsed
    return None


def _reject_message(pid: str, device: str, reason: str) -> str:
    """1.74.4: what the AI is told after Reject (only used when the user gave a reason)."""
    if reason.strip():
        return (f"User REJECTED proposal {pid} for device {device}. Their reason: {reason.strip()!r}. "
                "Do NOT re-propose the same change. Propose ONE corrected change that follows the "
                "reason, or ask the user if the reason is unclear.")
    return (f"User REJECTED proposal {pid} for device {device}. Do NOT retry the same change. "
            "Explain to the user what was rejected and ask how they'd like to proceed.")
