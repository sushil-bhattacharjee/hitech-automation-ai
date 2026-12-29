"""Google provider (1.90.0): open models that Google runs, paid per token (gpt-oss-120b).

Public site: the worker calls the gateway's unix socket with its own token; the gateway signs in to
Google and charges the user. On your own machine: set GOOGLE_AI_PROJECT to a Google Cloud project with
the Vertex AI API on; the sign-in is Google's own file (`gcloud auth application-default login`, also for
Docker) or the gcloud command (`gcloud auth login`). Steps: gpt-oss-120b.md.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Optional

import httpx

from .base import ChatMessage, ChatProvider, ChatResponse, ProviderError, ToolCall, ToolDefinition

# The name users pick -> Google's name for it
GOOGLE_MODELS = {"gpt-oss-120b": "openai/gpt-oss-120b-maas"}
# USD per million tokens (Google's list price, Dec 2026)
PRICING = {"gpt-oss-120b": {"input": 0.09, "output": 0.36}}
# The model thinks before it answers and Google counts that as output: room for it on top of the answer
THINKING_ROOM = 4096
EFFORT = os.environ.get("GOOGLE_AI_EFFORT", "high")     # low / medium / high: how long it thinks


def google_url(project: str) -> str:
    return f"https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/endpoints/openapi/chat/completions"


def _adc_file() -> Path:
    """The sign-in that `gcloud auth application-default login` saves."""
    return Path(os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
                or Path.home() / ".config/gcloud/application_default_credentials.json")


class GoogleProvider(ChatProvider):

    def __init__(self) -> None:
        self.uds = os.environ.get("GOOGLE_AI_UDS", "").strip()          # public site
        self.project = os.environ.get("GOOGLE_AI_PROJECT", "").strip()  # own machine
        self._token, self._token_until, self._from_file = "", 0.0, False

    @property
    def name(self) -> str:
        return "google"

    def is_available(self) -> bool:
        return bool(self.uds or (self.project and (_adc_file().is_file() or shutil.which("gcloud"))))

    async def list_models(self) -> list[str]:
        return list(GOOGLE_MODELS) if self.is_available() else []

    # ---------------------------------------------------------------- sign-in
    async def _file_token(self) -> str:
        """A token from Google's sign-in file; "" if there is none or it is no longer valid."""
        try:
            d = json.loads(_adc_file().read_text())
            if d.get("type") != "authorized_user":
                return ""
            async with httpx.AsyncClient(timeout=20) as client:
                r = await client.post("https://oauth2.googleapis.com/token", data={
                    "grant_type": "refresh_token", "client_id": d["client_id"],
                    "client_secret": d["client_secret"], "refresh_token": d["refresh_token"]})
            return r.json().get("access_token", "") if r.status_code == 200 else ""
        except (OSError, ValueError, KeyError, httpx.HTTPError):
            return ""

    async def _own_token(self) -> str:
        if self._token and time.time() < self._token_until:
            return self._token
        token = await self._file_token()
        if token:
            self._token, self._token_until, self._from_file = token, time.time() + 1500, True
            return token
        if not shutil.which("gcloud"):
            raise ProviderError("Google sign-in failed. Run: gcloud auth application-default login", status_code=401)
        p = await asyncio.create_subprocess_exec("gcloud", "auth", "print-access-token",
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, _ = await p.communicate()
        if p.returncode != 0 or not out.strip():
            raise ProviderError("Google sign-in failed on this machine. Run: gcloud auth application-default login", status_code=401)
        self._token, self._token_until, self._from_file = out.decode().strip(), time.time() + 1500, False
        return self._token

    async def _target(self) -> tuple[httpx.AsyncClient, str, dict]:
        timeout = httpx.Timeout(600.0, connect=10.0)
        if self.uds:
            return (httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=self.uds), timeout=timeout),
                    "http://claude-gateway/google/chat/completions",
                    {"x-api-key": os.environ.get("ANTHROPIC_API_KEY", "")})
        token = await self._own_token()
        headers = {"Authorization": f"Bearer {token}"}
        if self._from_file:                 # this kind of sign-in must also name the project that pays
            headers["x-goog-user-project"] = self.project
        return httpx.AsyncClient(timeout=timeout), google_url(self.project), headers

    # ---------------------------------------------------------------- request
    def _body(self, messages, model, max_tokens, temperature, tools=None) -> dict:
        system = "\n\n".join(m.content for m in messages if m.role == "system" and m.content.strip())
        out: list[dict] = [{"role": "system", "content": system}] if system else []
        for m in messages:
            if m.role == "system":
                continue
            if m.role == "assistant" and m.tool_calls:
                out.append({"role": "assistant", "content": m.content or "", "tool_calls": [
                    {"id": tc.id, "type": "function",
                     "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}
                    for tc in m.tool_calls]})
            elif m.role == "tool":
                out.append({"role": "tool", "tool_call_id": m.tool_call_id or "", "content": m.content})
            else:
                out.append({"role": m.role, "content": m.content})
        if not any(m["role"] == "user" for m in out):
            raise ProviderError("No user messages to send.", status_code=400)
        body = {"model": model if self.uds else GOOGLE_MODELS.get(model, model), "messages": out,
                "max_tokens": max_tokens + THINKING_ROOM, "temperature": 0.0 if tools else temperature,
                "reasoning_effort": EFFORT}
        if tools:
            body["tools"] = [{"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": t.parameters}} for t in tools]
        return body

    @staticmethod
    def _error(status: int, raw: str) -> ProviderError:
        msg = raw[:300]
        try:
            d = json.loads(raw)
            d = d[0] if isinstance(d, list) else d
            msg = (d.get("error") or {}).get("message") or msg
        except (ValueError, AttributeError, IndexError):
            pass
        if status == 429:
            msg = "Google is busy right now. Wait a moment and send it again, or pick another model."
        elif status in (403, 404) and os.environ.get("GOOGLE_AI_PROJECT"):
            msg += " (Check billing, the Vertex AI API and your role in the project: gpt-oss-120b.md.)"
        return ProviderError(f"gpt-oss on Google: {msg}", status_code=status if status in (400, 401, 403, 429) else 502)

    async def chat(self, messages: list[ChatMessage], model: str, max_tokens: int = 4096,
                   temperature: float = 0.2, tools: Optional[list[ToolDefinition]] = None) -> ChatResponse:
        body = self._body(messages, model, max_tokens, temperature, tools)
        client, url, headers = await self._target()
        t0 = time.time()
        try:
            async with client:
                r = await client.post(url, json=body, headers=headers)
                if r.status_code in (429, 500, 502, 503):       # busy: one more try
                    await asyncio.sleep(3)
                    r = await client.post(url, json=body, headers=headers)
        except httpx.RequestError as e:
            raise ProviderError(f"Cannot reach Google's AI service ({type(e).__name__})", status_code=503)
        if r.status_code != 200:
            raise self._error(r.status_code, r.text)
        try:
            d = r.json()
            choice = d["choices"][0]
            msg = choice["message"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise ProviderError("Google sent an answer that could not be read. Send it again.", status_code=502)

        calls: list[ToolCall] = []
        for raw in msg.get("tool_calls") or []:
            fn = raw.get("function") or {}
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {"_raw": args}
            # gpt-oss sometimes leaves its own marks behind the tool's name
            name = (fn.get("name") or "").split("<|")[0].strip()
            calls.append(ToolCall(id=raw.get("id") or f"call_{uuid.uuid4().hex[:12]}", name=name,
                                  arguments=args if isinstance(args, dict) else {"_raw": args}))
        u = d.get("usage") or {}
        tin, tout = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
        finish = choice.get("finish_reason")
        return ChatResponse(
            content=msg.get("content") or "", model=model, provider=self.name,
            input_tokens=tin, output_tokens=tout, cost_usd=self.estimate_cost(model, tin, tout),
            eval_duration_ms=(time.time() - t0) * 1000.0, tool_calls=calls,
            stop_reason="tool_use" if calls else "max_tokens" if finish == "length" else "end_turn")

    async def chat_stream(self, messages: list[ChatMessage], model: str, max_tokens: int = 4096,
                          temperature: float = 0.2):
        body = self._body(messages, model, max_tokens, temperature)
        body.update({"stream": True, "stream_options": {"include_usage": True}})
        client, url, headers = await self._target()
        t0, t_first, parts, usage, finish = time.time(), None, [], {}, None
        try:
            async with client, client.stream("POST", url, json=body, headers=headers) as r:
                if r.status_code != 200:
                    raise self._error(r.status_code, (await r.aread()).decode("utf-8", "replace"))
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        ev = json.loads(line[5:])
                    except ValueError:                      # "[DONE]"
                        continue
                    usage = ev.get("usage") or usage
                    for c in ev.get("choices") or []:
                        finish = c.get("finish_reason") or finish
                        delta = c.get("delta") or {}
                        if t_first is None and (delta.get("reasoning_content") or delta.get("content")):
                            t_first = time.time()           # thinking counts in the tokens, so in the time too
                        if delta.get("content"):
                            parts.append(delta["content"])
                            yield {"type": "delta", "text": delta["content"]}
        except httpx.RequestError as e:
            raise ProviderError(f"Cannot reach Google's AI service ({type(e).__name__})", status_code=503)
        t_end = time.time()
        tin, tout = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
        yield {"type": "done", "response": ChatResponse(
            content="".join(parts), model=model, provider=self.name, input_tokens=tin, output_tokens=tout,
            cost_usd=self.estimate_cost(model, tin, tout), eval_duration_ms=(t_end - t0) * 1000.0,
            stop_reason="max_tokens" if finish == "length" else "end_turn",
            extra={"first_token_ms": ((t_first or t_end) - t0) * 1000.0,
                   "gen_ms": (t_end - (t_first or t_end)) * 1000.0})}

    def estimate_cost(self, model: str, input_tokens: int, output_tokens: int) -> Optional[float]:
        """Your own project: Google's list price. Public site: what the site charges (whole cents, at least 1)."""
        charged = self.site_charge(model, input_tokens, output_tokens)
        if charged is not None:
            return charged
        p = PRICING.get(model)
        return round((input_tokens * p["input"] + output_tokens * p["output"]) / 1e6, 6) if p else None
