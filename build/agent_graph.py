"""The AI agent of AI Chat: a LangGraph graph (1.92.0; the only agent since 1.93.0, before there was also a plain loop).

    START -> model -> tools -> model ... -> END
                        |
                        v  a change was proposed
                     approval   (interrupt: the run waits for the user's Approve or Reject)
                        |
                     apply  -> verify -> model
                        '-> END            (rejected without a reason)

What it does:
  * a waiting approval is saved in <state folder>/agent_paused/, so it is still there after a restart of the app
  * after an approved change the code reads the device again (tools/verify.py) and tells the model what is really there;
    a wrong result may be corrected, MAX_FIXES times at most, each time with a new approval
  * the write tools offered are only those of the transport that the user named (NETCONF when none is named)

Everything in the state is plain data. Logins are never in it: the provider and the device login travel in the run context.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

from typing_extensions import TypedDict

from agent import (DEFAULT_MAX_ITERATIONS, AgentResult, AgentStep, _clear_cancel, _extract_approval_pending, _reject_message,
                   clear_progress, is_cancelled, set_progress)
from llm_providers import ChatMessage, ProviderError, ToolCall
from tools import DeviceContext, audit, cli_tools, execute_tool, get_tool_definitions, mcp_bridge, netconf_tools, restconf_tools, verify

log = logging.getLogger("agent.graph")

MAX_FIXES = 3                      # corrected changes after a check that found a difference
EXTRA_STEPS = 3                    # more model calls after each approval
KEEP_SECONDS = 12 * 3600           # a waiting approval is dropped after 12 hours
FOCUS_TOKENS, FOCUS_STEPS = 10_000, 4
FOCUS_TEXT = ("FOCUS REMINDER: You have already gathered substantial data via tool calls. Now produce the final answer using only what "
              "you already have. Do not call more tools unless absolutely necessary. Only call exact tool names from the registered "
              "tool list, never invent names.")
NOT_RUN = ("Not run: the run paused for approval of an earlier change in the same step. If this call is still needed, make it again now "
           "(a change will ask for approval again).")

RESTCONF = {"propose_restconf_post", "propose_restconf_put", "propose_restconf_patch", "propose_restconf_delete"}
WRITES = {"netconf": {"propose_edit_config"}, "restconf": RESTCONF, "cli": {"propose_cli_config"}}
ALL_WRITES = set().union(*WRITES.values())
BY_CODE = {"apply_edit_config", "apply_restconf_change"}      # the graph applies an approved change itself
_WORDS = {"netconf": r"\bnetconf\b", "restconf": r"\brestconf\b", "cli": r"\b(cli|netmiko|ssh)\b"}


def available() -> bool:
    return importlib.util.find_spec("langgraph") is not None


# ------------------------------------------------------------------ the state: plain data only
class State(TypedDict, total=False):
    run_id: str
    model: str
    max_tokens: int
    num_ctx: int
    limit: int                     # model calls allowed
    step: int
    history: list                  # messages as dicts
    trace: list                    # AgentStep as dicts
    calls: list                    # tool calls of this step that are still to run
    transports: list               # allowed for changes in this run
    focused: bool
    nudged: bool
    may_save: bool                 # the user spoke of saving
    fixes: int                     # corrected changes used
    pending: Optional[dict]        # the proposal that waits, as the approval window needs it
    pending_call: str
    decision: Optional[dict]
    applied: Optional[dict]        # result of the last approved change, until it is checked
    tokens_in: int
    tokens_out: int
    cost: float
    model_calls: list              # 1.93.0: tokens and speed of every model call
    stopped: Optional[str]
    answer: str


@dataclass
class Run:
    """What the nodes need and what is never saved."""
    provider: Any
    device: DeviceContext


def _msg(role: str, content: str, calls=None, call_id=None) -> dict:
    return {"role": role, "content": content, "calls": calls, "call_id": call_id}


def _to_chat(m: dict) -> ChatMessage:
    return ChatMessage(role=m["role"], content=m["content"], tool_call_id=m["call_id"],
                       tool_calls=[ToolCall(**c) for c in m["calls"]] if m["calls"] else None)


def _step(**kw) -> dict:
    return asdict(AgentStep(**kw))


def transports_for(messages) -> list:
    """The transport for changes: the newest message of the user that names one decides; NETCONF when none does."""
    for m in reversed(messages):
        if m.role != "user":
            continue
        own = re.sub(r"(?s)^\[Attached context from the active pane\]\n```.*?\n```\n", "", m.content or "").lower()
        named = [t for t, w in _WORDS.items() if re.search(w, own)]
        if named:
            return named
    return ["netconf"]


def _asks_to_save(messages) -> bool:
    return any(m.role == "user" and re.search(r"(?i)\b(sav(e|ed|ing)|start-?up|wr(ite)?\s*mem\w*|permanent(ly)?|persist\w*|copy\s+run\w*)\b", m.content or "")
               for m in messages)


def _refused_tool(name: str, s: State) -> str:
    """Why a tool that is not offered is not run ('' = run it). A model can name a tool that it was not given."""
    if name in BY_CODE:
        return f"[error] {name} is not for you: an approved change is applied and checked by the software."
    if name not in ALL_WRITES:
        return ""
    if s["fixes"] >= MAX_FIXES:
        return f"[error] no more changes in this run: {MAX_FIXES} corrections did not work. Tell the user what the device has now."
    if not any(name in WRITES[t] for t in s["transports"]):
        return (f"[error] {name} is not allowed here: the user asked for {' / '.join(t.upper() for t in s['transports'])}. "
                f"Use {', '.join(sorted(set().union(*(WRITES[t] for t in s['transports']))))}.")
    return ""


def _speed(n: int, r, took: float) -> dict:
    """1.93.0: how fast the model wrote. Ollama tells its own writing time (exact); for the others it is tokens / time of the
    whole call, so the waiting and the reading of the question count too."""
    writing = (r.extra or {}).get("gen_ms")
    ms = writing or r.eval_duration_ms or took * 1000
    out = r.output_tokens or 0
    return {"iteration": n, "model": r.model, "tokens_in": r.input_tokens or 0, "tokens_out": out, "seconds": took, "cost_usd": r.cost_usd,
            "tokens_per_sec": round(out / (ms / 1000), 1) if out and ms else None, "exact": bool(writing)}


# ------------------------------------------------------------------ nodes
async def model_node(s: State, runtime) -> dict:
    n = s["step"] + 1
    if is_cancelled(s["run_id"]):
        return _end(s, n, "cancelled", "⏹ Cancelled by user.")
    if n > s["limit"]:
        return _end(s, s["step"], "max_iterations", f"⚠️ Stopped after {s['limit']} steps without a final answer. "
                    "Ask in smaller parts, or use a stronger model.", error=True)
    history, out = list(s["history"]), {"step": n}
    if not s["focused"] and (s["tokens_in"] >= FOCUS_TOKENS or n > FOCUS_STEPS):
        history.append(_msg("system", FOCUS_TEXT))
        out["focused"] = True
    tools = [t for t in get_tool_definitions() if not _refused_tool(t.name, s)]
    set_progress(s["run_id"], step=n, limit=s["limit"], doing="model", tool=None, tokens=s["tokens_in"] + s["tokens_out"],
                 cost_usd=s["cost"])
    start = time.monotonic()
    for again in (True, False):
        try:
            r = await runtime.context.provider.chat(messages=[_to_chat(m) for m in history], model=s["model"], tools=tools,
                                                    max_tokens=s["max_tokens"])
            break
        except ProviderError as e:
            if again and re.search("parsing tool call|repeat limit", str(e)):   # 1.92.1: a local model lost its way: once more
                continue
            return _end(s, n, "error", f"⚠️ {e}", error=True)
    took = round(time.monotonic() - start, 2)
    info = dict(iteration=n, input_tokens=r.input_tokens, output_tokens=r.output_tokens, cost_usd=r.cost_usd, model=r.model,
                elapsed_seconds=took)
    out.update(tokens_in=s["tokens_in"] + (r.input_tokens or 0), tokens_out=s["tokens_out"] + (r.output_tokens or 0),
               cost=s["cost"] + (r.cost_usd or 0.0), model_calls=(s.get("model_calls") or []) + [speed := _speed(n, r, took)])
    set_progress(s["run_id"], tokens=out["tokens_in"] + out["tokens_out"], tokens_per_sec=speed["tokens_per_sec"], exact=speed["exact"],
                 cost_usd=out["cost"])
    trace = list(s["trace"])
    if r.content and r.content.strip():
        trace.append(_step(kind="llm_text", text=r.content, **info))
    if not r.tool_calls and not (r.content or "").strip() and not s.get("nudged"):     # 1.92.1: an empty answer: ask once more
        history.append(_msg("system", "Your last answer was empty. Answer the user now: what was done, or what went wrong and what to do."))
        return {**out, "history": history, "trace": trace, "calls": [], "nudged": True}
    if not r.tool_calls:
        trace.append(_step(kind="final", text=r.content, **info))
        return {**out, "history": history, "trace": trace, "calls": [], "stopped": "completed", "answer": r.content or "⚠️ The model gave no answer. Ask again, or use a stronger model."}
    calls = [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in r.tool_calls]
    history.append(_msg("assistant", r.content, calls=calls))
    return {**out, "history": history, "trace": trace, "calls": calls}


async def tools_node(s: State, runtime) -> dict:
    history, trace, n = list(s["history"]), list(s["trace"]), s["step"]
    for i, c in enumerate(s["calls"]):
        if is_cancelled(s["run_id"]):
            return {**_end({**s, "trace": trace}, n, "cancelled", "⏹ Cancelled by user."), "history": history}
        if c["name"] == "propose_cli_config" and c["arguments"].get("save") and not s.get("may_save"):
            c = {**c, "arguments": {**c["arguments"], "save": False}}           # 1.92.2: to startup only when the user asked for it
        trace.append(_step(kind="tool_call", iteration=n, tool_name=c["name"], tool_args=c["arguments"]))
        set_progress(s["run_id"], doing="tool", tool=c["name"])
        start, no = time.monotonic(), _refused_tool(c["name"], s)
        output, error = (no, True) if no else await execute_tool(ToolCall(**c), runtime.context.device)
        ask = _extract_approval_pending(output)
        if ask is not None:
            trace.append(_step(kind="tool_result", iteration=n, tool_name=c["name"],
                               tool_result=f"⏸ Awaiting human approval (proposal_id={ask.get('proposal_id')})"))
            return {"history": history, "trace": trace, "calls": s["calls"][i + 1:], "pending": ask, "pending_call": c["id"],
                    "decision": None}
        trace.append(_step(kind="tool_result", iteration=n, tool_name=c["name"], tool_result=output, is_error=error,
                           elapsed_seconds=round(time.monotonic() - start, 2)))
        history.append(_msg("tool", output, call_id=c["id"]))
    return {"history": history, "trace": trace, "calls": []}


def approval_node(s: State) -> dict:
    """The run stops here. It goes on with the user's decision, also in a new process."""
    from langgraph.types import interrupt
    return {"decision": interrupt(s["pending"])}


async def apply_node(s: State) -> dict:
    pid, yes, reason = s["pending"].get("proposal_id", ""), bool(s["decision"]["approved"]), (s["decision"].get("reason") or "").strip()
    start = time.monotonic()
    set_progress(s["run_id"], step=s["step"], limit=s["limit"], doing="apply" if yes else "model", tool=None, tokens=s["tokens_in"] + s["tokens_out"],
                 cost_usd=s["cost"])
    result, bad, tool = await _decide(pid, yes)
    audit.log_event("agent_resumed", run_id=s["run_id"], proposal_id=pid, approved=yes, engine="graph")
    device = s["pending"].get("device_name") or "(unknown)"
    text = (f"User approved proposal {pid}. {tool} result: {result}" if yes else _reject_message(pid, device, reason))
    trace = s["trace"] + [_step(kind="tool_result", iteration=s["step"], tool_name=tool, tool_result=text, is_error=yes and bad,
                                elapsed_seconds=round(time.monotonic() - start, 2))]
    out = {"trace": trace, "applied": {"text": text, "error": yes and bad, "approved": yes, "pid": pid}, "limit": s["limit"] + EXTRA_STEPS}
    if not yes and not reason:
        return {**out, **_end({**s, "trace": trace}, s["step"], "rejected", f"❌ Rejected: nothing was changed on {device}.")}
    return out


async def verify_node(s: State) -> dict:
    """Read the device again (no AI), and give the model one answer: what was done and what is there now."""
    a, trace, fixes = s["applied"], list(s["trace"]), s["fixes"]
    text = a["text"]
    if a["approved"]:
        p, state = _APPLIED.pop(a["pid"], None) or _proposal(a["pid"]), "different" if a["error"] else ""
        if p is not None:                                  # also after an error: part of the change, or all of it, may be there
            start = time.monotonic()
            set_progress(s["run_id"], doing="check", tool=None)
            state, found = await verify.check(p)
            state = "different" if a["error"] and state != "ok" else state
            trace.append(_step(kind="tool_result", iteration=s["step"], tool_name="check on the device", tool_result=found,
                               is_error=found.startswith("✘"), elapsed_seconds=round(time.monotonic() - start, 2)))
            text += "\n" + found
        if state == "ok":
            fixes = 0
            text += ("\nThe device refused this request, but what the user wants is already so on the device. Do not propose it again; tell the user."
                     if a["error"] else
                     "\nThis check was done by the software: do not read the same thing again. Go on, or answer the user.")
        elif state == "different":
            fixes += 1
            text += ("\nPropose ONE corrected change, or explain to the user why it cannot be done." if fixes < MAX_FIXES else
                     f"\nThis was try {MAX_FIXES}: do not propose again. Tell the user what the device has now and what to check.")
    history = s["history"] + [_msg("tool", text, call_id=s["pending_call"])]
    for c in s["calls"]:                                   # calls of the same step after the change: the model's API wants an answer to each
        history.append(_msg("tool", NOT_RUN, call_id=c["id"]))
        trace.append(_step(kind="tool_result", iteration=s["step"], tool_name="(not run)", tool_result=NOT_RUN))
    return {"history": history, "trace": trace, "calls": [], "fixes": fixes, "pending": None, "decision": None, "applied": None}


def _end(s: State, n: int, why: str, text: str, error: bool = False) -> dict:
    return {"step": n, "stopped": why, "answer": text, "calls": [],
            "trace": s["trace"] + [_step(kind="final", iteration=n, text=text, is_error=error)]}


# ------------------------------------------------------------------ proposals: they live in the module of their transport
_APPLIED: dict[str, Any] = {}      # a NETCONF proposal leaves its store when it is applied; kept here for the check


def _store(pid: str):
    """(the dict that holds this proposal, its class)"""
    if pid.startswith("mcpprop_"):
        return mcp_bridge._PENDING, mcp_bridge._Proposal
    if pid.startswith("rcprop_"):
        return restconf_tools._RESTCONF_PENDING, restconf_tools.PendingRestconfProposal
    if pid.startswith("cliprop_"):
        return cli_tools._PENDING, cli_tools.PendingCli
    return netconf_tools._PENDING, netconf_tools.PendingProposal


def _proposal(pid: str):
    return None if pid.startswith("mcpprop_") else _store(pid)[0].get(pid)


async def _decide(pid: str, yes: bool) -> tuple[str, bool, str]:
    """Send an approved change, or note the rejection. (result, is it an error, name for the trace)"""
    if pid.startswith("mcpprop_"):
        text, err = await mcp_bridge.decide(pid, yes)
        return text, err, "cml_apply" if yes else "cml_proposal"
    if pid.startswith("cliprop_"):
        text = await cli_tools.decide(pid, yes)
        return text, text.startswith("["), "apply_cli_config" if yes else "propose_cli_config"
    if pid.startswith("rcprop_"):
        restconf_tools.set_restconf_decision(pid, yes)
        text = await restconf_tools.tool_apply_restconf_change({"proposal_id": pid}) if yes else ""
        return text, text.startswith("["), "apply_restconf_change" if yes else "propose_restconf"
    netconf_tools.set_proposal_decision(pid, yes)
    if not yes:
        return "", False, "propose_edit_config"
    if (p := netconf_tools.get_proposal(pid)) is not None:
        _APPLIED[pid] = p
    text = await netconf_tools.tool_apply_edit_config({"proposal_id": pid})
    return text, text.startswith("["), "apply_edit_config"


# ------------------------------------------------------------------ the graph
_GRAPH = None


def graph():
    """Built at first use: importing LangGraph takes a moment."""
    global _GRAPH
    if _GRAPH is None:
        os.environ["LANGSMITH_TRACING"] = os.environ["LANGCHAIN_TRACING_V2"] = "false"     # nothing goes to LangSmith
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.graph import END, START, StateGraph
        from langgraph.runtime import Runtime
        for f in (model_node, tools_node):
            f.__annotations__["runtime"] = Runtime[Run]
        g = StateGraph(State, context_schema=Run)
        g.add_node("model", model_node)
        g.add_node("tools", tools_node)
        g.add_node("approval", approval_node)
        g.add_node("apply", apply_node)
        g.add_node("verify", verify_node)
        g.add_edge(START, "model")
        g.add_conditional_edges("model", lambda s: END if s.get("stopped") else "tools" if s["calls"] else "model", ["tools", "model", END])
        g.add_conditional_edges("tools", lambda s: END if s.get("stopped") else "approval" if s.get("pending") else "model",
                                ["approval", "model", END])
        g.add_edge("approval", "apply")
        g.add_conditional_edges("apply", lambda s: END if s.get("stopped") else "verify", ["verify", END])
        g.add_edge("verify", "model")
        _GRAPH = g.compile(checkpointer=InMemorySaver())
    return _GRAPH


def _config(run_id: str) -> dict:
    return {"configurable": {"thread_id": run_id}, "recursion_limit": 200}


# ------------------------------------------------------------------ waiting approvals on disk
def _folder() -> Path:
    from tools.state_dir import STATE_DIR
    return Path(STATE_DIR) / "agent_paused"


def _good_id(run_id: Optional[str]) -> bool:
    return bool(re.fullmatch(r"run_[A-Za-z0-9]{6,40}", run_id or ""))


def _save(run_id: str, state: State, device: DeviceContext) -> None:
    store, _ = _store(state["pending"].get("proposal_id", ""))
    p = store.get(state["pending"].get("proposal_id", ""))
    # the login typed into the page is not saved; a device of the inventory has its login there
    where = {k: getattr(device, k) for k in ("host", "port", "device_type", "timeout")}
    try:
        folder = _folder()
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f"{run_id}.tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump({"saved": time.time(), "state": state, "device": where, "proposal": asdict(p) if p else None}, f)
        tmp.replace(folder / f"{run_id}.json")
    except Exception as e:                                 # the run still waits in memory
        log.warning("could not save the waiting run %s: %s", run_id, type(e).__name__)


def _load(run_id: str) -> Optional[dict]:
    if not _good_id(run_id):
        return None
    try:
        d = json.loads((_folder() / f"{run_id}.json").read_text())
        return d if time.time() - d["saved"] < KEEP_SECONDS else None
    except (OSError, ValueError, KeyError):
        return None


def _drop(run_id: str) -> None:
    if _good_id(run_id):
        (_folder() / f"{run_id}.json").unlink(missing_ok=True)


def is_waiting(run_id: str) -> bool:
    return _load(run_id) is not None or run_id in _WAITING


_WAITING: dict[str, Run] = {}      # runs of this process that wait for a decision


def waiting() -> list[dict]:
    """The approvals that wait, newest first; old ones are removed."""
    out = []
    for f in _folder().glob("run_*.json") if _folder().is_dir() else []:
        d = _load(f.stem)
        if d is None:
            f.unlink(missing_ok=True)
            continue
        ask = next((m["content"] for m in reversed(d["state"]["history"]) if m["role"] == "user"), "")
        out.append({"run_id": f.stem, "saved": d["saved"], "question": ask[-300:], "model": d["state"]["model"],
                    "pending_proposal": d["state"]["pending"], "total_cost_usd": d["state"]["cost"]})
    return sorted(out, key=lambda x: -x["saved"])


# ------------------------------------------------------------------ run and resume
async def _go(run_id: str, start, run: Run) -> AgentResult:
    g, cfg = graph(), _config(run_id)
    netconf_tools.set_agent_run_id(run_id)
    try:
        await g.ainvoke(start, cfg, context=run)
        snap = await g.aget_state(cfg)
        s: State = snap.values
        paused = "approval" in snap.next
        if paused:
            _WAITING[run_id] = run
            _save(run_id, s, run.device)
        else:
            await g.checkpointer.adelete_thread(run_id)
        return AgentResult(
            final_answer="⏸ Awaiting your approval for the proposed change." if paused else s.get("answer", ""),
            trace=[AgentStep(**t) for t in s["trace"]], iterations=s["step"],
            stopped_reason="awaiting_approval" if paused else s["stopped"],
            total_input_tokens=s["tokens_in"], total_output_tokens=s["tokens_out"], total_cost_usd=s["cost"],
            model_calls=s.get("model_calls") or [], run_id=run_id, pending_proposal=s["pending"] if paused else None)
    except Exception:
        await g.checkpointer.adelete_thread(run_id)
        raise
    finally:
        netconf_tools.close_all_sessions_for_run(run_id)
        netconf_tools.set_agent_run_id(None)
        _clear_cancel(run_id)
        clear_progress(run_id)


async def run_agent(provider, model: str, user_messages: list, system_prompt: str, device_ctx: DeviceContext,
                    max_iterations: int = DEFAULT_MAX_ITERATIONS, max_tokens: int = 2048, external_run_id: Optional[str] = None,
                    num_ctx: int = 0) -> AgentResult:
    """One question to the agent: until its answer, or until a change waits for Approve."""
    try:
        if await mcp_bridge.ensure_ready() and mcp_bridge.tool_definitions():
            system_prompt += mcp_bridge.system_hint()
    except Exception:
        log.exception("cml-mcp bridge")
    from tools import netbox_tools
    if netbox_tools.tool_definitions():
        system_prompt += netbox_tools.HINT
    run_id = external_run_id if _good_id(external_run_id) and not is_waiting(external_run_id) else "run_" + uuid.uuid4().hex[:12]
    state: State = dict(
        run_id=run_id, model=model, max_tokens=max_tokens, num_ctx=num_ctx, limit=max_iterations, step=0,
        history=[_msg("system", system_prompt)] + [_msg(m.role, m.content) for m in user_messages],
        trace=[], calls=[], transports=transports_for(user_messages), may_save=_asks_to_save(user_messages), focused=False, fixes=0, pending=None, pending_call="",
        decision=None, applied=None, tokens_in=0, tokens_out=0, cost=0.0, model_calls=[], stopped=None, answer="")
    return await _go(run_id, state, Run(provider, device_ctx))


async def continue_agent(run_id: str, approved: bool, reason: str, provider_for) -> AgentResult:
    """Go on after Approve or Reject. provider_for(model, num_ctx) gives the provider again."""
    from langgraph.types import Command
    d, run = _load(run_id), _WAITING.pop(run_id, None)
    if run is None and d is None:
        return AgentResult(final_answer="⚠️ This change does not wait any more: it was decided already, or it is older than "
                                        f"{KEEP_SECONDS // 3600} hours. Ask again.", stopped_reason="error")
    if run is None:                                         # the app was restarted: rebuild the run from the file
        s = d["state"]
        run = Run(provider_for(s["model"], s.get("num_ctx", 0)), DeviceContext(**d["device"]))   # an error here: the change still waits
        _drop(run_id)                                       # from here on it cannot be approved a second time
        store, kind = _store(s["pending"]["proposal_id"])
        if d["proposal"]:
            store.setdefault(s["pending"]["proposal_id"], kind(**d["proposal"]))
        await graph().aupdate_state(_config(run_id), s, as_node="tools")
        await graph().ainvoke(None, _config(run_id), context=run)      # up to the same interrupt
        log.info("run %s goes on after a restart", run_id)
    _drop(run_id)
    return await _go(run_id, Command(resume={"approved": approved, "reason": reason}), run)
