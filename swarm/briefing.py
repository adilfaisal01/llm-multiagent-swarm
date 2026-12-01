"""Front-of-house briefing — turn a WorkPlan into per-worker strategies.

The router (``swarm/router.py``) owns the *work order*: recipe, skill, tools,
worker count, execution mode, research mode and answer type. This module does
the one thing left — say "alright, here is your work" to each worker.

Two layers, deliberately separated:

``compose_briefing(plan)``
    Deterministic. The first N angles of the recipe's ordered pool, verbatim,
    with a generic plan and verification hint. No model call, so a plan of N
    always yields exactly N briefs.

``compose_strategies(plan, ...)``
    The front-of-house model refines each brief into a concrete search plan.
    It writes **strategies only**: it cannot change the skill, the tools, the
    worker count, the mode, or the answer type — those are re-imposed from the
    plan after parsing, so a model that tries to reassign the team is ignored.

Usage:
    from swarm.briefing import compose_briefing, compose_strategies

    strategies = compose_strategies(plan, model="deepseek-v4.1-flash:cloud",
                                    config=cfg, cost=cost)
    # -> exactly plan.num_workers dicts, each with worker_name / angle /
    #    search_plan / verification_hint, ready for build_worker_prompt().
"""

from __future__ import annotations

import json
import re

from .llm import call_llm
from .prompts import load_prompt, render_prompt

# Used when a recipe's pool is shorter than the batch size (should not happen
# while every recipe ships 5 angles, but a custom menu could).
_GENERIC_ANGLE = "open investigation — establish the core facts"

_GENERIC_PLAN = "Investigate this angle directly and record what you find."
_GENERIC_HINT = "Verify every claim against a second, independent source."


def compose_briefing(plan) -> list[dict]:
    """Build the deterministic per-worker briefs from a WorkPlan.

    Each brief takes its *angle* from the recipe's ordered pool (the first N),
    so the most important angles survive a small batch. No model is called.

    Args:
        plan: A ``swarm.router.WorkPlan``.

    Returns:
        Exactly ``plan.num_workers`` dicts with ``worker_name``, ``angle``,
        ``search_plan`` and ``verification_hint``.
    """
    angles = list(plan.dispatched_angles())
    while len(angles) < plan.num_workers:
        angles.append(_GENERIC_ANGLE)

    briefs = []
    for i, angle in enumerate(angles[: plan.num_workers]):
        briefs.append({
            "worker_name": f"Worker {i + 1}",
            "angle": angle,
            "search_plan": f"{_GENERIC_PLAN} Your angle: {angle}",
            "verification_hint": _GENERIC_HINT,
        })
    return briefs


def _angles_block(plan) -> str:
    """Render the dispatched angles as a numbered list for the prompt."""
    angles = list(plan.dispatched_angles())
    while len(angles) < plan.num_workers:
        angles.append(_GENERIC_ANGLE)
    return "\n".join(f"  {i + 1}. {a}" for i, a in enumerate(angles[: plan.num_workers]))


def _mode_note(plan) -> str:
    """Explain the fixed execution mode, so the briefs fit it."""
    if plan.mode == "pipeline":
        return (
            "EXECUTION IS PIPELINE. This runs strictly in sequence: worker i "
            "receives worker i-1's output as context. Write each plan so it can "
            "consume the previous worker's findings, and make the FIRST brief "
            "produce clean, self-contained material the chain can build on."
        )
    return (
        "EXECUTION IS PARALLEL. Every worker runs independently and no worker "
        "sees another's output, so each brief must stand alone."
    )


def _extract_json(text: str) -> dict | None:
    """Pull the JSON object out of a model reply, tolerating fences and truncation.

    A long batch of briefs can hit the output-token cap mid-string, leaving
    invalid JSON. Rather than discard the whole reply, the last resort recovers
    every *complete* strategy object it can — each entry is a flat object, so a
    balanced ``{...}`` blob that parses on its own is trustworthy. Missing
    entries are padded by the caller.
    """
    fenced = re.search(r"```(?:json)?\s*\n?(\{.*?\})\n?\s*```", text, re.DOTALL)
    if fenced:
        try:
            return json.loads(fenced.group(1))
        except json.JSONDecodeError:
            pass
    braced = re.search(r"\{.*\"strategies\".*\}", text, re.DOTALL)
    if braced:
        try:
            return json.loads(braced.group(0))
        except json.JSONDecodeError:
            pass
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        pass

    salvaged = _salvage_strategies(text)
    if salvaged:
        return {"strategies": salvaged}
    return None


def _salvage_strategies(text: str) -> list[dict]:
    """Recover complete flat strategy objects from a truncated reply.

    Each strategy entry contains no nested objects, so ``\\{[^{}]*\\}`` matches
    a whole entry without risking a partial one. Entries that do not parse, or
    that carry no ``search_plan``, are dropped.
    """
    found: list[dict] = []
    for blob in re.findall(r"\{[^{}]*\}", text):
        if "search_plan" not in blob:
            continue
        try:
            entry = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            found.append(entry)
    return found


def _reconcile(raw: object, plan, briefs: list[dict]) -> list[dict]:
    """Force whatever the model returned back onto the plan's work order.

    The model may return too many, too few, malformed, or over-reaching
    entries. The plan wins on every count that matters:

    * exactly ``plan.num_workers`` strategies, never more (no padding a 2-worker
      batch up to 5);
    * the *angle* is always the recipe's, never the model's invention;
    * ``worker_name`` is always ``Worker <n>``;
    * any ``bundle`` / ``skill`` / ``tools`` / ``mode`` key the model emits is
      dropped — it cannot reassign the team;
    * a missing or empty plan falls back to the deterministic brief.
    """
    entries = raw if isinstance(raw, list) else []
    out = []
    for i in range(plan.num_workers):
        base = briefs[i]
        entry = entries[i] if i < len(entries) and isinstance(entries[i], dict) else {}
        search_plan = str(entry.get("search_plan") or "").strip()
        hint = str(entry.get("verification_hint") or "").strip()
        out.append({
            "worker_name": f"Worker {i + 1}",
            "angle": base["angle"],
            "search_plan": search_plan or base["search_plan"],
            "verification_hint": hint or base["verification_hint"],
        })
    return out


def compose_strategies(
    plan,
    *,
    model: str,
    config: dict | None = None,
    stream_cb=None,
    retry_cfg: dict | None = None,
    cost=None,
    model_rates: dict | None = None,
) -> list[dict]:
    """Have the front-of-house model write the per-worker briefs.

    Args:
        plan: A ``swarm.router.WorkPlan`` — the fixed work order.
        model: Model tag for the briefing call.
        config: Loaded swarm config dict.
        stream_cb: Optional ``callable(chunk, phase)`` for streamed tokens.
        retry_cfg: Optional retry policy.
        cost: Optional ``RunCost`` accumulator.
        model_rates: Optional ``{input_per_1k, output_per_1k}``.

    Returns:
        Exactly ``plan.num_workers`` strategy dicts. On a model or JSON failure
        the deterministic ``compose_briefing(plan)`` is returned, so a failed
        briefing degrades to a generic plan rather than aborting the run.
    """
    briefs = compose_briefing(plan)
    tools = ", ".join(plan.recipe.tool_names()) or "none"

    try:
        prompt = render_prompt(
            "strategies",
            recipe_name=plan.recipe.name,
            recipe_description=plan.recipe.description,
            skill=plan.recipe.skill,
            tools=tools,
            num_workers=plan.num_workers,
            mode=plan.mode,
            research_mode=plan.recipe.research_mode,
            answer_type=plan.answer_type,
            goal=plan.goal,
            angles=_angles_block(plan),
            mode_note=_mode_note(plan),
        )
        system_prompt = load_prompt("strategies_system")
    except (FileNotFoundError, KeyError):
        return briefs

    content = call_llm(
        model,
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        config=config,
        stream=stream_cb is not None,
        temperature=0.2,
        # No output budget: 2048 truncated a 3-worker batch mid-JSON and 4096
        # still truncated a 5-worker batch (both verified). Omitting the key lets
        # the server's own default apply — measured at 6115 tokens with
        # finish_reason "stop", so long briefs finish instead of being cut.
        timeout=60,
        purpose="briefing",
        retry_cfg=retry_cfg,
        cost=cost,
        model_rates=model_rates,
        stream_cb=stream_cb,
    )

    if not isinstance(content, str) or not content:
        return briefs
    if content.startswith("[LLM error"):
        return briefs

    parsed = _extract_json(content)
    if not isinstance(parsed, dict):
        return briefs

    return _reconcile(parsed.get("strategies"), plan, briefs)
