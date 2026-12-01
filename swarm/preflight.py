"""Preflight — the orchestrator analyzes the question and generates worker strategies.

Instead of hardcoded angles like "Cover ORIGINS and HISTORY," the
preflight pass uses the orchestrator model to:
1. Figure out what kind of answer is needed (number, name, phrase, etc.)
2. Assign the right skills to each worker
3. Generate specific search strategies for each worker
4. Give workers a clear, actionable plan for finding the exact answer
"""

import json
import re
import sys

from .llm import call_llm
from .prompts import load_prompt, render_prompt
from .skills import get_skill_registry


def _skill_descriptions() -> str:
    """Descriptions of all discovered skills for the preflight LLM."""
    return get_skill_registry().descriptions_for_llm()


def _valid_skill(name: str) -> str:
    """Return a valid skill name, warning and falling back to 'default'."""
    if get_skill_registry().get(name) is not None:
        return name
    print(f"  [WARN] Unknown skill '{name}', falling back to 'default'", file=sys.stderr)
    return "default"


def analyze_question(goal: str, model: str,
                     config: dict | None = None,
                     num_workers: int = 3,
                     stream_cb=None, retry_cfg: dict | None = None,
                     cost=None, model_rates: dict | None = None) -> dict:
    """Use the orchestrator model to analyze a question and generate strategies.

    Returns:
        dict with:
        - answer_type: "number", "name", "phrase", "date", "other"
        - research_mode: "objective" or "subjective"
        - bundles: list of N bundle names, one per worker
        - model_for_bundle: dict mapping bundle name to recommended model
        - strategies: list of N dicts, each with:
            - worker_name: suggested name
            - search_plan: specific search strategy
            - verification_hint: how to verify the answer
    """
    bundle_descriptions = _skill_descriptions()

    prompt = render_prompt(
        "preflight",
        goal=goal,
        num_workers=num_workers,
        bundle_descriptions=bundle_descriptions,
    )
    system_prompt = load_prompt("preflight_system")

    content = call_llm(
        model,
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        config=config,
        stream=stream_cb is not None,
        temperature=0.2,
        # No output budget: this returns a JSON array of N strategies plus
        # skills/mode, and 2048 could truncate it into unparseable JSON.
        timeout=60,
        purpose="preflight",
        retry_cfg=retry_cfg,
        cost=cost,
        model_rates=model_rates,
        stream_cb=stream_cb,
    )

    if content.startswith("[LLM error"):
        return {
            "answer_type": "other",
            "bundles": ["default"] * num_workers,
            "strategies": [
                {"worker_name": f"Worker {i+1}", "search_plan": "Search for the answer directly.", "verification_hint": "Verify with a second source."}
                for i in range(num_workers)
            ],
        }

    # Try to extract JSON from the response
    try:
        parsed = _extract_json(content)
        # Support both old format (strategies + skills) and new format (workers array)
        if parsed:
            if "workers" in parsed:
                # New format: workers array with bundle, depends_on, search_plan
                workers = parsed["workers"][:num_workers]
                while len(workers) < num_workers:
                    workers.append({"bundle": "default", "depends_on": None,
                                    "search_plan": "Search for the answer directly.",
                                    "verification_hint": "Verify with a second source."})

                skills = [w.get("bundle", "default") for w in workers]
                valid_skills = [_valid_skill(b) for b in skills]
                depends_on = [w.get("depends_on") for w in workers]

                strategies = []
                for i, w in enumerate(workers):
                    strategies.append({
                        "worker_name": f"Worker {i+1}",
                        "search_plan": w.get("search_plan", "Search for the answer directly."),
                        "verification_hint": w.get("verification_hint", "Verify with a second source."),
                    })

                return {
                    "answer_type": parsed.get("answer_type", "other"),
                    "research_mode": parsed.get("research_mode", "objective"),
                    "mode": parsed.get("mode", "parallel"),
                    "skills": valid_skills,
                    "depends_on": depends_on,
                    "strategies": strategies,
                }

            elif "strategies" in parsed:
                # Old format: strategies array + skills array (backward compat)
                strategies = parsed["strategies"][:num_workers]
                while len(strategies) < num_workers:
                    strategies.append({
                        "worker_name": f"Worker {len(strategies)+1}",
                        "search_plan": "Search for the answer directly.",
                        "verification_hint": "Verify with a second source."
                    })

                skills = parsed.get("skills", parsed.get("bundles", []))
                valid_skills = [_valid_skill(b) for b in skills[:num_workers]]
                while len(valid_skills) < num_workers:
                    valid_skills.append("default")

                return {
                    "answer_type": parsed.get("answer_type", "other"),
                    "research_mode": parsed.get("research_mode", "objective"),
                    "mode": "parallel",
                    "skills": valid_skills,
                    "depends_on": [None] * num_workers,
                    "strategies": strategies,
                }
    except Exception:
        pass

    # Fallback
    return {
        "answer_type": "other",
        "research_mode": "objective",
        "mode": "parallel",
        "skills": ["default"] * num_workers,
        "depends_on": [None] * num_workers,
        "strategies": [
            {"worker_name": f"Worker {i+1}", "search_plan": "Search for the answer directly.", "verification_hint": "Verify with a second source."}
            for i in range(num_workers)
        ],
    }


def _extract_json(text: str) -> dict | None:
    """Extract a JSON object from text, handling markdown fences."""
    # Try to find a JSON block
    match = re.search(r"```(?:json)?\s*\n?({.*?})\n?\s*```", text, re.DOTALL)
    if match:
        return json.loads(match.group(1))

    # Try to find a JSON object directly
    match = re.search(r"\{.*\"strategies\".*\}", text, re.DOTALL)
    if match:
        return json.loads(match.group(0))

    # Try parsing the whole thing
    return json.loads(text)


def build_worker_prompt(goal: str, strategy: dict, answer_type: str,
                        worker_name: str, tool_bundle: str = "default",
                        research_mode: str = "objective") -> str:
    """Build a worker system prompt optimized for exact-answer finding.

    This is the key difference from the generic prompt: it tells the
    worker what kind of answer to look for and gives them a specific
    search plan. The rules are customized based on the tool bundle
    and the research mode (objective vs subjective).
    """
    answer_type_hints = {
        "number": "The answer is a NUMBER. Be precise. Check for units, commas, and formatting.",
        "name": "The answer is a NAME (person, place, thing). Get the exact spelling.",
        "phrase": "The answer is a PHRASE or short sentence. Get the exact wording.",
        "date": "The answer is a DATE. Be specific about year/month/day format.",
        "other": "The answer is a specific fact. Get the exact wording.",
    }

    hint = answer_type_hints.get(answer_type, "The answer is a specific fact. Get the exact wording.")

    mode_rules = render_prompt(f"mode_{research_mode}")
    skill = get_skill_registry().get(tool_bundle)
    if skill is not None and skill.prompt:
        bundle_rules = skill.prompt
    else:
        default_skill = get_skill_registry().get("default")
        bundle_rules = default_skill.prompt if default_skill else ""

    return render_prompt(
        "worker",
        worker_name=worker_name,
        goal=goal,
        answer_type=answer_type.upper(),
        answer_hint=hint,
        search_plan=strategy['search_plan'],
        verification_hint=strategy.get('verification_hint', 'Verify with a second source.'),
        mode_rules=mode_rules,
        bundle_rules=bundle_rules,
    )