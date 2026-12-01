"""Shared LLM chat helper — retry/backoff, streaming, and cost accounting.

Centralizes the repeated chat calls that used to live in worker.py,
synthesis.py, and preflight.py. Speaks the OpenAI-compatible
``/v1/chat/completions`` protocol, which covers OpenAI, Anthropic (compat
layer), Ollama (``/v1``), Groq, Together, DeepSeek, OpenRouter, vLLM, etc.

When the optional ``litellm`` package is installed (``pip install -e
".[providers]"``), calls route through it for native provider support and
normalized tool calls; otherwise a stdlib urllib implementation is used.

Usage:
    from swarm.llm import call_llm, RunCost

    cost = RunCost()
    text = call_llm("deepseek-v4-flash:cloud", messages, purpose="synthesis",
                    cost=cost, stream_cb=lambda chunk, phase: print(chunk))
    print(cost.completion_tokens)
"""

from __future__ import annotations

import contextlib
import json
import random
import time
import urllib.error
import urllib.request
import warnings
from dataclasses import dataclass, field
from typing import Literal, overload

from . import model_registry
from .providers import resolve_endpoint, should_use_litellm

# Output ceilings are NOT declared here. They live in ``swarm/models.toml`` and
# are read by ``swarm.model_registry`` — one owner per fact.
#
# A cap ABOVE a model's real ceiling is not a soft failure: the request returns
# HTTP 400 and the call produces NOTHING. That is why a ceiling is only ever
# recorded from a measurement, never guessed, and why the default is to omit
# the key entirely rather than send a number.
#
# ``clamp_max_tokens`` exists for the one remaining case: a caller that states a
# genuine budget (``complexity.py`` asking for one digit) gets it trimmed to the
# model's recorded ceiling.


def clamp_max_tokens(model: str, max_tokens: int) -> int:
    """Clamp an explicit output BUDGET to the model's known ceiling.

    Only ever applied to an explicit budget (e.g. ``complexity.py`` asking for
    one digit). "Let the model decide" is expressed by OMITTING the key, never
    by sending a guessed number — see ``max_tokens_param``. A model with no
    known ceiling is left alone rather than guessed at.

    The ceiling is read from ``swarm/models.toml`` via ``model_registry`` —
    there is no in-code fallback table, so a model's ceiling has exactly one
    owner.
    """
    requested = int(max_tokens)
    ceiling = model_registry.max_output(model)
    if ceiling is None:
        return requested
    return min(requested, ceiling)


def max_tokens_param(model: str, max_tokens: int | None) -> dict:
    """Build the ``max_tokens`` payload fragment — or ``{}`` to omit the key.

    ``None`` means "hold the model's own default", so the key is left out
    entirely. Verified on Ollama 0.40.17: a request with no ``max_tokens``
    produced 6115 completion tokens with ``finish_reason: "stop"``, i.e. no
    truncation. Because a server cannot exceed its own default either,
    omitting also removes the HTTP 400 that an oversized guessed ceiling
    causes — the failure mode this table exists to work around.

    An explicit value is a real budget and is clamped to the model's known
    ceiling when one exists.

    A provider that *requires* the key (Anthropic's native Messages API, for
    one) declares ``requires_max_tokens = true`` plus a ``max_output`` in
    ``models.toml``; that row is the only case where an unspecified budget
    still sends a number.

    Args:
        model: API model tag, as sent on the wire.
        max_tokens: Explicit budget, or ``None`` to defer to the server.

    Returns:
        ``{}`` when the key must be omitted, else ``{"max_tokens": n}``.
    """
    if max_tokens is None:
        if model_registry.requires_max_tokens(model):
            required = model_registry.max_output(model)
            if required:
                return {"max_tokens": required}
        return {}
    return {"max_tokens": clamp_max_tokens(model, max_tokens)}


@dataclass
class RunCost:
    """Accumulated token + wall-time accounting for a run.

    All fields default to 0 so missing response fields never raise.
    ``estimated_cost_usd`` is only nonzero when the caller supplies model
    cost rates (config ``model_costs``) or the LiteLLM path computes it;
    otherwise it stays 0.
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    seconds: float = 0.0
    estimated_cost_usd: float = 0.0
    calls: int = 0

    def add(self, prompt: int = 0, completion: int = 0, seconds: float = 0.0,
            rates: dict | None = None):
        """Accumulate one call's usage. ``rates`` is {input_per_1k, output_per_1k}."""
        self.prompt_tokens += int(prompt or 0)
        self.completion_tokens += int(completion or 0)
        self.seconds += float(seconds or 0.0)
        self.calls += 1
        if rates:
            in_rate = float(rates.get("input_per_1k", 0.0))
            out_rate = float(rates.get("output_per_1k", 0.0))
            self.estimated_cost_usd += (
                (self.prompt_tokens / 1000.0) * in_rate
                + (self.completion_tokens / 1000.0) * out_rate
            )

    def to_dict(self) -> dict:
        """JSON-serializable summary for the run result dict."""
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            "seconds": round(self.seconds, 2),
            "calls": self.calls,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
        }


def _retry_policy(retry_cfg: dict | None) -> dict:
    """Normalize a retry config dict to {max_attempts, base_delay, max_delay}."""
    cfg = retry_cfg or {}
    return {
        "max_attempts": int(cfg.get("max_attempts", 3)),
        "base_delay": float(cfg.get("base_delay", 0.5)),
        "max_delay": float(cfg.get("max_delay", 4.0)),
    }


def _should_retry(exc: Exception) -> bool:
    """True if the exception is transient (network / 5xx / timeout)."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500 or exc.code == 429
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError, OSError)):
        return True
    # LiteLLM raises its own exception types; treat rate-limit / connection /
    # timeout as transient.
    try:
        from litellm.exceptions import (  # type: ignore[import-not-found]
            APIConnectionError,
            RateLimitError,
            Timeout,
        )
        if isinstance(exc, (RateLimitError, APIConnectionError, Timeout)):
            return True
    except ImportError:
        pass
    return False


def _retry_after_seconds(exc: Exception) -> float | None:
    """Honor Retry-After on 429 responses, else None."""
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
        try:
            return float(exc.headers.get("Retry-After", ""))
        except (ValueError, TypeError):
            return None
    return None


def _backoff_delay(attempt: int, policy: dict, retry_after: float | None) -> float:
    """Exponential backoff with jitter, capped at max_delay."""
    if retry_after is not None:
        return min(retry_after, policy["max_delay"])
    base = policy["base_delay"] * (2 ** (attempt - 1))
    return min(base + random.uniform(0, base * 0.25), policy["max_delay"])


# call_llm returns a plain string by default and the full message dict only when
# return_message=True. Spelled out as overloads so every caller resolves to a
# single type: without them, ``str | dict`` leaks into all six call sites and
# each one looks like a type error even though the runtime contract is exact.
@overload
def call_llm(
    model: str,
    messages: list,
    *,
    config: dict | None = None,
    ollama_base: str | None = None,
    stream: bool = False,
    temperature: float = 0.3,
    max_tokens: int | None = None,
    tools: list | None = None,
    timeout: int = 120,
    purpose: str = "chat",
    retry_cfg: dict | None = None,
    cost: RunCost | None = None,
    model_rates: dict | None = None,
    stream_cb=None,
    return_message: Literal[False] = False,
) -> str: ...


@overload
def call_llm(
    model: str,
    messages: list,
    *,
    config: dict | None = None,
    ollama_base: str | None = None,
    stream: bool = False,
    temperature: float = 0.3,
    max_tokens: int | None = None,
    tools: list | None = None,
    timeout: int = 120,
    purpose: str = "chat",
    retry_cfg: dict | None = None,
    cost: RunCost | None = None,
    model_rates: dict | None = None,
    stream_cb=None,
    return_message: Literal[True],
) -> dict: ...


def call_llm(
    model: str,
    messages: list,
    *,
    config: dict | None = None,
    ollama_base: str | None = None,
    stream: bool = False,
    temperature: float = 0.3,
    max_tokens: int | None = None,
    tools: list | None = None,
    timeout: int = 120,
    purpose: str = "chat",
    retry_cfg: dict | None = None,
    cost: RunCost | None = None,
    model_rates: dict | None = None,
    stream_cb=None,
    return_message: bool = False,
) -> str | dict:
    """Call an OpenAI-compatible chat API with retry/backoff and streaming.

    Args:
        model: Model tag, ``provider/name`` (e.g. ``openai/gpt-4o``) or a
            bare tag (e.g. ``deepseek-v4-flash:cloud`` → ollama provider).
        messages: Chat messages list (system/user/assistant/tool).
        config: Loaded swarm config dict. May contain a ``providers`` block
            (``{base_url, api_key_env}`` per provider) and ``use_litellm``.
        ollama_base: Deprecated. If set, overrides the resolved endpoint
            with an ollama-style base URL (``/v1`` appended).
        stream: If True, yield chunks via ``stream_cb`` and return the
            accumulated text. If False, return the full text.
        stream_cb: Optional ``callable(chunk: str, phase: str)`` invoked for
            each streamed chunk. ``phase`` is the ``purpose`` value.
        cost: Optional RunCost accumulator. Populated with token usage.
        model_rates: Optional {input_per_1k, output_per_1k} for cost estimation.
        max_tokens: Explicit output BUDGET. ``None`` (the default) omits the
            key entirely so the server applies the model's own default —
            verified on Ollama 0.40.17 to stop naturally at 6115 tokens
            rather than truncate. Pass a number only when a short answer is
            genuinely wanted (e.g. one digit); it is clamped to the model's
            known ceiling.
        retry_cfg: Optional {max_attempts, base_delay, max_delay}.
        return_message: If True, return the full message dict (including
            ``tool_calls``) instead of just the text content. On failure
            still returns the ``[LLM error: ...]`` string.

    Returns:
        The model's text content (empty string on unrecoverable failure),
        or the full message dict when ``return_message`` is True.
    """
    base_url, api_model, headers, api_key = resolve_endpoint(model, config or {})

    if ollama_base is not None:
        warnings.warn(
            "ollama_base is deprecated; use config={'providers': {...}}",
            DeprecationWarning,
            stacklevel=2,
        )
        base_url = ollama_base.rstrip("/") + "/v1"

    if should_use_litellm(config, model):
        return _call_via_litellm(
            api_model, messages, base_url=base_url, api_key=api_key,
            headers=headers, stream=stream, temperature=temperature,
            max_tokens=max_tokens, tools=tools, timeout=timeout,
            purpose=purpose, retry_cfg=retry_cfg, cost=cost,
            model_rates=model_rates, stream_cb=stream_cb,
            return_message=return_message,
        )
    return _call_native(
        api_model, messages, base_url=base_url, headers=headers,
        stream=stream, temperature=temperature, max_tokens=max_tokens,
        tools=tools, timeout=timeout, purpose=purpose, retry_cfg=retry_cfg,
        cost=cost, model_rates=model_rates, stream_cb=stream_cb,
        return_message=return_message,
    )


def _call_native(
    model: str,
    messages: list,
    *,
    base_url: str,
    headers: dict,
    stream: bool,
    temperature: float,
    max_tokens: int | None,
    tools: list | None,
    timeout: int,
    purpose: str,
    retry_cfg: dict | None,
    cost: RunCost | None,
    model_rates: dict | None,
    stream_cb,
    return_message: bool,
) -> str | dict:
    """OpenAI-compatible chat via stdlib urllib (no external deps)."""
    policy = _retry_policy(retry_cfg)
    payload = {
        "model": model,
        "messages": messages,
        "stream": stream,
        "temperature": temperature,
    }
    # No stated budget -> omit the key and let the server apply the model's own
    # default. Verified: no truncation, and no oversized-ceiling HTTP 400.
    payload.update(max_tokens_param(model, max_tokens))
    if tools:
        payload["tools"] = tools

    data = json.dumps(payload).encode()
    url = f"{base_url.rstrip('/')}/chat/completions"
    last_exc: Exception | None = None
    healed = False
    start = time.time()

    for attempt in range(1, policy["max_attempts"] + 1):
        req = urllib.request.Request(url, data=data, headers=headers)
        start = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if stream:
                    text = _read_stream(resp, stream_cb, purpose)
                else:
                    result = json.loads(resp.read())
                    # Account usage BEFORE any early return: worker tool rounds
                    # pass return_message=True, and returning first made every
                    # one of those calls invisible to RunCost.
                    if cost is not None:
                        usage = result.get("usage", {})
                        cost.add(
                            prompt=usage.get("prompt_tokens", 0),
                            completion=usage.get("completion_tokens", 0),
                            seconds=time.time() - start,
                            rates=model_rates,
                        )
                    message = result["choices"][0]["message"]
                    if return_message:
                        return message
                    text = message.get("content", "") or ""
                return text
        except Exception as e:
            last_exc = e
            # Recover from a rejected budget by OMITTING it. A 400 on a request
            # that carries max_tokens almost always means "budget above this
            # model's ceiling", and omission is the primitive now: drop the key
            # and retry once, instead of caching a magic number in a table.
            if (
                isinstance(e, urllib.error.HTTPError)
                and e.code == 400
                and "max_tokens" in payload
                and not healed
            ):
                detail = ""
                with contextlib.suppress(Exception):
                    detail = e.read().decode()
                if "max_tokens" in detail or "maximum output tokens" in detail:
                    healed = True
                    payload.pop("max_tokens", None)
                    data = json.dumps(payload).encode()
                    if attempt < policy["max_attempts"]:
                        continue
            if not _should_retry(e):
                break
            if attempt < policy["max_attempts"]:
                delay = _backoff_delay(attempt, policy, _retry_after_seconds(e))
                time.sleep(delay)

    if cost is not None:
        cost.add(seconds=time.time() - start, rates=model_rates)
    return f"[LLM error: {last_exc}]" if last_exc else ""


def _read_stream(resp, stream_cb, purpose: str) -> str:
    """Consume an OpenAI SSE streaming response, forwarding chunks."""
    chunks = []
    for line in resp:
        line = line.strip()
        if not line or not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            break
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            continue
        delta = obj.get("choices", [{}])[0].get("delta", {}).get("content", "")
        if delta:
            chunks.append(delta)
            if stream_cb:
                stream_cb(delta, purpose)
    return "".join(chunks)


def _call_via_litellm(
    model: str,
    messages: list,
    *,
    base_url: str,
    api_key: str | None,
    headers: dict,
    stream: bool,
    temperature: float,
    max_tokens: int | None,
    tools: list | None,
    timeout: int,
    purpose: str,
    retry_cfg: dict | None,
    cost: RunCost | None,
    model_rates: dict | None,
    stream_cb,
    return_message: bool,
) -> str | dict:
    """LiteLLM transport — delegates to ``litellm.completion``.

    LiteLLM normalizes provider differences (auth, streaming, tool calls,
    vision content) behind one call. ``api_base``/``api_key`` are passed
    explicitly so behavior matches the native path regardless of env.
    """
    try:
        import litellm  # type: ignore[import-not-found]
    except ImportError:
        raise RuntimeError(
            "litellm not installed; install with: pip install -e .[providers]"
        )

    policy = _retry_policy(retry_cfg)
    kwargs = {
        "model": model,
        "messages": messages,
        "api_base": base_url,
        "api_key": api_key,
        "stream": stream,
        "temperature": temperature,
        "timeout": timeout,
        "num_retries": 0,  # our own retry policy below
    }
    # Same rule as the native path: no stated budget -> omit the key.
    kwargs.update(max_tokens_param(model, max_tokens))
    if tools:
        kwargs["tools"] = tools

    last_exc: Exception | None = None
    start = time.time()
    text = ""
    msg: dict | None = None

    for attempt in range(1, policy["max_attempts"] + 1):
        start = time.time()
        try:
            response = litellm.completion(**kwargs)
            if stream:
                text = ""
                for chunk in response:
                    delta = chunk.choices[0].delta.content or ""
                    if delta:
                        text += delta
                        if stream_cb:
                            stream_cb(delta, purpose)
                return text

            if return_message:
                msg = response.choices[0].message.model_dump()
            else:
                msg = None
                text = response.choices[0].message.content or ""

            if cost is not None:
                usage = getattr(response, "usage", None)
                if usage is not None:
                    cost.add(
                        prompt=getattr(usage, "prompt_tokens", 0) or 0,
                        completion=getattr(usage, "completion_tokens", 0) or 0,
                        seconds=time.time() - start,
                        rates=model_rates,
                    )
                try:
                    cost.estimated_cost_usd += float(
                        litellm.completion_cost(completion_response=response)
                    )
                except Exception:
                    pass  # pricing table may not cover this model

            return msg if (return_message and msg is not None) else text
        except Exception as e:
            last_exc = e
            if not _should_retry(e):
                break
            if attempt < policy["max_attempts"]:
                delay = _backoff_delay(attempt, policy, _retry_after_seconds(e))
                time.sleep(delay)

    if cost is not None:
        cost.add(seconds=time.time() - start, rates=model_rates)
    return f"[LLM error: {last_exc}]" if last_exc else ""
