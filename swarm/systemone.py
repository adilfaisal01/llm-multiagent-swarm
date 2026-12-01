"""System One decision helper — typed questions in, one JSON answer out.

System One models (Clef and friends) answer a ``state`` against a schema of
typed questions (``choice``, ``noul``, ``score``) through Ollama's
``/v1/systemone`` endpoint. This is **not** the OpenAI-compatible chat
protocol: there are no messages, tools, streaming, or generation controls,
and the response is a single JSON object. It therefore cannot go through
``swarm.llm.call_llm`` — hence this separate stdlib-only client.

Wire facts verified on this box (Ollama 0.40.17, ``clef:27b-cloud``):
    * ``score`` answers are a probability-weighted average over zero-based
      criterion indices, never an integer, and not normalized to 0–1.
    * ``usage.output_tokens`` is always 0 (scoring happens internally), so a
      router call costs input tokens only.
    * ``state`` may be a string, object, or array; objects are serialized.
    * Errors come back as HTTP 400/404 with ``{"error": "... (ref: <uuid>)"}``.
    * Hard limits: ``score`` 2–10 levels, ``choice`` 2–255 options.

Usage:
    from swarm.systemone import (
        ask_choice, choice_question, score_question, score_level,
    )

    answers, usage = ask_choice(
        {"goal": goal, "file": name, "code": src},
        {
            "work_type": choice_question("Which kind of work?", MENU),
            "difficulty": score_question("How hard?", DIFFICULTY),
        },
        model="clef:27b-cloud",
        config=config,
    )
    level = score_level(answers["difficulty"])  # 0..len(criteria)-1
"""

from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from .llm import RunCost, _backoff_delay, _retry_policy, _should_retry

# Question-name rule from the /v1/systemone spec: <= 100 chars, ASCII
# letters/digits and ``_ . -`` only.
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
# Ollama appends a support reference to its error strings.
_REF_RE = re.compile(r"\(ref:\s*([0-9a-fA-F-]+)\)")

SCORE_MIN_LEVELS, SCORE_MAX_LEVELS = 2, 10
CHOICE_MIN_OPTIONS, CHOICE_MAX_OPTIONS = 2, 255
# The only schemes this client will open; a config-supplied base URL is
# untrusted input, so ``file:`` and custom schemes are refused outright.
_ALLOWED_SCHEMES = ("http", "https")


def _check_scheme(url: str) -> None:
    """Refuse anything but http/https before opening a socket.

    Raises:
        SystemOneError: The URL scheme is missing or not http/https.
    """
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise SystemOneError(
            f"refusing to open {url!r}: scheme must be http or https"
        )


class SystemOneError(RuntimeError):
    """A System One call could not produce answers.

    Attributes:
        status: HTTP status code, or ``None`` for transport failures.
        ref: Ollama's support reference extracted from the error text.
    """

    def __init__(self, message: str, *, status: int | None = None,
                 ref: str | None = None):
        super().__init__(message)
        self.status = status
        self.ref = ref


# ─── Question builders (validate locally, so bad schemas never hit HTTP) ───


def choice_question(instructions: str, criteria: dict) -> dict:
    """Build a ``choice`` question.

    Args:
        instructions: What to decide, in prose (or any JSON-serializable
            content).
        criteria: Option key → description (``None`` for a bare label).
            Between 2 and 255 options.

    Returns:
        The question dict for the ``questions`` map.

    Raises:
        ValueError: Fewer than 2 options, more than 255, or a blank key.
    """
    if not isinstance(criteria, dict):
        raise ValueError("choice criteria must be an object (option -> description)")
    if not (CHOICE_MIN_OPTIONS <= len(criteria) <= CHOICE_MAX_OPTIONS):
        raise ValueError(
            f"choice criteria must contain {CHOICE_MIN_OPTIONS}–"
            f"{CHOICE_MAX_OPTIONS} options, got {len(criteria)}"
        )
    if any(not str(k).strip() for k in criteria):
        raise ValueError("choice criteria keys must not be blank")
    return {"type": "choice", "instructions": instructions, "criteria": criteria}


def score_question(instructions: str, criteria: list) -> dict:
    """Build a ``score`` question.

    Args:
        instructions: What to rate, in prose.
        criteria: Descriptions ordered from the lowest level (index 0) to the
            highest. Between 2 and 10 levels; the answer's ``score`` is a
            weighted average over these zero-based indices.

    Returns:
        The question dict for the ``questions`` map.

    Raises:
        ValueError: Fewer than 2 levels, more than 10, or a non-string entry.
    """
    if not isinstance(criteria, (list, tuple)):
        raise ValueError("score criteria must be an ordered list of descriptions")
    if not (SCORE_MIN_LEVELS <= len(criteria) <= SCORE_MAX_LEVELS):
        raise ValueError(
            f"score criteria must contain {SCORE_MIN_LEVELS}–"
            f"{SCORE_MAX_LEVELS} levels, got {len(criteria)}"
        )
    if any(not isinstance(c, str) or not c.strip() for c in criteria):
        raise ValueError("score criteria entries must be non-empty strings")
    return {"type": "score", "instructions": instructions, "criteria": list(criteria)}


def noul_question(instructions: str, criteria: dict | None = None) -> dict:
    """Build a yes/no (``noul``) question, optionally with ``true``/``false``."""
    q: dict = {"type": "noul", "instructions": instructions}
    if criteria is not None:
        q["criteria"] = criteria
    return q


# ─── Response helpers ───


def score_level(answer: dict, *, levels: int | None = None) -> int:
    """Round a ``score`` answer to a zero-based level index.

    System One returns a fractional weighted average (e.g. ``2.9652``), never
    an integer. Python's built-in ``round`` is banker's rounding — it maps
    ``2.5 -> 2`` but ``3.5 -> 4`` — so midpoints would flip inconsistently.
    ``floor(score + 0.5)`` rounds half up, which is what a level mapping wants.

    Args:
        answer: A ``score`` answer dict (``{"score": float, ...}``).
        levels: Number of criteria supplied. When given, the result is clamped
            to ``0..levels-1`` so an out-of-range score cannot escape.

    Returns:
        The zero-based level index.
    """
    raw = answer.get("score", 0.0)
    try:
        level = math.floor(float(raw) + 0.5)
    except (TypeError, ValueError):
        level = 0
    if levels:
        try:
            top = int(levels) - 1
        except (TypeError, ValueError):
            top = level
        level = max(0, min(top, level))
    return level


def systemone_url(base_url: str) -> str:
    """Build the ``/v1/systemone`` URL from an OpenAI-style base URL.

    ``swarm_config.json`` stores ``http://localhost:11434/v1`` (already
    ``/v1``-suffixed), so only ``/systemone`` is appended. A bare host gets
    ``/v1/systemone``.
    """
    base = (base_url or "").rstrip("/")
    if not base:
        base = "http://localhost:11434/v1"
    if base.endswith("/v1"):
        return f"{base}/systemone"
    return f"{base}/v1/systemone"


def _base_url_for(model: str, config: dict | None) -> tuple[str, str, dict]:
    """Resolve ``(base_url, api_model, headers)`` for a System One model tag."""
    from .providers import resolve_endpoint

    base_url, api_model, headers, _key = resolve_endpoint(model, config or {})
    return base_url, api_model, headers


def _parse_error(body: str, status: int) -> SystemOneError:
    """Turn an HTTP error body into a SystemOneError with status + ref."""
    message = body.strip()
    try:
        payload = json.loads(body)
        if isinstance(payload, dict) and payload.get("error"):
            message = str(payload["error"])
    except (json.JSONDecodeError, TypeError):
        pass
    match = _REF_RE.search(message)
    return SystemOneError(message or f"HTTP {status}", status=status,
                          ref=match.group(1) if match else None)


# ─── The call ───


def systemone_decide(
    state,
    questions: dict,
    *,
    model: str,
    config: dict | None = None,
    timeout: int = 120,
    retry_cfg: dict | None = None,
    cost: RunCost | None = None,
    model_rates: dict | None = None,
):
    """Ask a System One model and return ``(answers, usage)``.

    Args:
        state: The material to decide about. A string, or a JSON-serializable
            object/array (serialized for the request) — pass ``{"goal": ...,
            "code": ...}`` when the decision should see structured input.
        questions: ``{name: question}`` from ``choice_question`` /
            ``score_question`` / ``noul_question``.
        model: Model tag (``clef:27b-cloud``, ``clef-flash:9b``, …). Resolved
            through ``swarm.providers`` like any other tag.
        config: Loaded swarm config dict (for the ``providers`` block).
        timeout: Per-attempt socket timeout in seconds.
        retry_cfg: Optional ``{max_attempts, base_delay, max_delay}``, same
            shape as ``call_llm``.
        cost: Optional ``RunCost`` accumulator.
        model_rates: Optional ``{input_per_1k, output_per_1k}``.

    Returns:
        ``(answers, usage)`` — the ``answers`` map keyed by question name, and
        the ``usage`` dict (``{"input_tokens": int, "output_tokens": 0}``).

    Raises:
        ValueError: A question name is invalid, or ``questions`` is empty.
        SystemOneError: The endpoint returned an error or was unreachable.
    """
    if not questions:
        raise ValueError("at least one question is required")
    for name in questions:
        if not _NAME_RE.match(str(name)):
            raise ValueError(
                f"question name {name!r} must be 1–100 ASCII letters, digits, "
                "or '_ . -'"
            )

    base_url, api_model, headers = _base_url_for(model, config)
    url = systemone_url(base_url)
    _check_scheme(url)
    payload = {"model": api_model, "state": state, "questions": questions}
    data = json.dumps(payload).encode()

    policy = _retry_policy(retry_cfg)
    last_exc: Exception | None = None

    for attempt in range(1, policy["max_attempts"] + 1):
        # _check_scheme() above rejects anything but http/https, so the
        # bandit S310 audit on these two lines is satisfied.
        req = urllib.request.Request(  # noqa: S310
            url, data=data, headers=dict(headers), method="POST"
        )
        start = time.time()
        retry_after: float | None = None
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                body = resp.read().decode()
            try:
                result = json.loads(body)
            except json.JSONDecodeError as exc:
                raise SystemOneError(
                    f"non-JSON response: {body[:200]}"
                ) from exc
            if isinstance(result, dict) and result.get("error"):
                raise _parse_error(body, 200)
            answers = result.get("answers")
            if not isinstance(answers, dict) or not answers:
                raise SystemOneError("response contained no answers")
            usage = result.get("usage") or {}
            if cost is not None:
                cost.add(
                    prompt=usage.get("input_tokens", 0),
                    completion=usage.get("output_tokens", 0),
                    seconds=time.time() - start,
                    rates=model_rates,
                )
            return answers, usage
        except SystemOneError:
            raise
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode()
            except (OSError, ValueError):
                body = ""
            err = _parse_error(body, exc.code)
            last_exc = err
            if not _should_retry(exc):
                raise err from None
            # Honor Retry-After on 429 before the exception loses its headers.
            if exc.code == 429:
                try:
                    retry_after = float(exc.headers.get("Retry-After", ""))
                except (TypeError, ValueError, AttributeError):
                    retry_after = None
        except Exception as exc:  # noqa: BLE001 - transport/parse failures
            last_exc = exc
            if not _should_retry(exc):
                raise SystemOneError(f"{type(exc).__name__}: {exc}") from exc

        if attempt < policy["max_attempts"]:
            time.sleep(_backoff_delay(attempt, policy, retry_after))

    if isinstance(last_exc, SystemOneError):
        raise last_exc
    raise SystemOneError(f"{type(last_exc).__name__}: {last_exc}")


# Friendly alias — the module reads better as ``ask_choice`` at call sites.
ask_choice = systemone_decide
