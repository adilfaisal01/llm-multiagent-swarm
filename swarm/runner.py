"""High-level runner — the library entry point for the swarm.

Usage as a library:
    from swarm.runner import run_swarm

    result = run_swarm("What is the capital of France?", mix=True)
    print(result["workers"][0]["response"][:200])
"""

import os
import sys

from . import config as cfg
from .llm import RunCost
from .orchestrator import orchestrate


def run_swarm(
    goal: str,
    *,
    workers: int | None = None,
    auto: bool = False,
    router: bool = False,
    mix: bool = False,
    model: str | None = None,
    angle: str | None = None,
    config_path: str | None = None,
    skill: str | None = None,
    json_mode: bool = False,
    ollama_host: str | None = None,
    synthesize: bool = True,
    progress_callback=None,
    stream_callback=None,
    ai_credibility: bool = True,
    report: bool = False,
) -> dict:
    """Run the swarm and return results.

    This is the main library entry point. Handles config loading,
    complexity estimation, and orchestration in one call.

    Args:
        goal: Research question.
        workers: Number of workers (1-5). If None and auto=False, defaults to 3.
        auto: Let Clef order and size the batch (implies ``router``).
        router: Route through ``swarm.router.route()`` — one System One call
            decides the recipe (skill/tools), the difficulty (worker count) and
            the execution mode. Off by default; also settable as ``use_router``
            in config.
        mix: Use mixed models (Vera/Cyrus/Romy/Ash/Zara).
        model: Model for uniform mode (ignored if mix=True).
        angle: Optional top-level angle prepended to all workers.
        config_path: Path to JSON config file. Defaults to SWARM_CONFIG env or swarm_config.json.
        skill: Named skill from swarm/skills/. Loads its team.json if present.
        json_mode: Return JSON-serializable output.
        ollama_host: Ollama base URL. Defaults to OLLAMA_HOST env or http://localhost:11434.
        progress_callback: Optional callable(event, payload) for live UI updates.
        stream_callback: Optional callable(chunk, phase) receiving streamed
            tokens from preflight and synthesis (phase in {"preflight",
            "synthesis"}).
        ai_credibility: If True, an LLM judge refines source credibility
            scores into Bayesian posteriors (default True).
        report: If True, synthesize into a structured report (exec summary,
            findings, analysis, implications, recommendations) instead of an
            analytical take.

    Returns:
        Dict with keys: goal, num_workers, models, wall_time_s, workers, scratchpad.
    """
    # Load config
    config_path = config_path or cfg.CONFIG_PATH
    loaded_config = cfg.load_swarm_config(config_path)
    defaults = cfg.get_defaults(loaded_config)

    # Deprecated: ollama_host overrides the ollama provider base URL.
    if ollama_host:
        import warnings
        warnings.warn(
            "ollama_host is deprecated; use config providers block instead",
            DeprecationWarning,
            stacklevel=2,
        )
        raw = ollama_host if ollama_host.startswith("http") else f"http://{ollama_host}"
        loaded_config.setdefault("providers", {})
        loaded_config["providers"].setdefault("ollama", {})
        loaded_config["providers"]["ollama"]["base_url"] = raw.rstrip("/") + "/v1"

    # Mirror vision_model config to env so the vision tool can read it
    # (hybrid: config drives env, tool reads env).
    if loaded_config and loaded_config.get("vision_model"):
        os.environ["SWARM_VISION_MODEL"] = loaded_config["vision_model"]

    # If a skill is named, load its team.json (if it ships one) as the config
    skill_team = None
    if skill:
        from .skills import get_skill_registry
        skill_team = get_skill_registry().load_team(skill)
        if skill_team:
            loaded_config = skill_team
            defaults = cfg.get_defaults(loaded_config)
            if not mix:
                mix = True
                print(f"  [INFO] Skill '{skill}' ships a team — enabling --mix to use it", file=sys.stderr)
        else:
            print(f"  [INFO] Skill '{skill}' has no team.json — using preflight-generated team", file=sys.stderr)
    elif loaded_config and loaded_config.get("skill"):
        # --config JSON may declare a skill: use its prompt body + tools with the JSON's team
        from .skills import get_skill_registry
        cfg_skill = loaded_config.get("skill")
        if cfg_skill and get_skill_registry().get(cfg_skill) is None:
            print(f"  [WARN] Config references unknown skill '{cfg_skill}', ignoring", file=sys.stderr)
            cfg_skill = None
        skill = cfg_skill

    # Pull goal and angle from config if not set
    if not goal:
        goal = loaded_config.get("goal", "") if loaded_config else ""
    if not angle:
        angle = loaded_config.get("angle", "") if loaded_config else ""

    if not goal or not goal.strip():
        print("  [ERROR] --goal cannot be empty. Swarm needs a question to research!", file=sys.stderr)
        sys.exit(1)

    # Determine worker count
    explicit_workers = None if workers is None else min(max(workers, 1), 5)

    # The router owns the triad: recipe (skill/tools) + difficulty (N) + mode.
    # --auto is the historical spelling of "let the decider size the batch", so
    # it now implies the router rather than a second, separate LLM estimate.
    use_router = bool(router or auto or (loaded_config or {}).get("use_router"))
    cost = RunCost()
    work_plan = None

    if use_router:
        from .router import route

        work_plan = route(
            goal,
            config=loaded_config,
            model=(loaded_config or {}).get("router_model"),
            cost=cost,
            model_rates=defaults["model_costs"],
            retry_cfg=defaults["retry"],
        )
        if explicit_workers is not None and explicit_workers != work_plan.num_workers:
            # An explicit --workers is user intent, so it wins — but the plan
            # must carry it too, or the briefs and the batch would disagree.
            from dataclasses import replace

            routed_n = work_plan.num_workers
            work_plan = replace(work_plan, num_workers=explicit_workers)
            print(f"  [ROUTER] --workers {explicit_workers} overrides the routed "
                  f"N={routed_n} (difficulty {work_plan.difficulty_level}/5)",
                  file=sys.stderr)
        num_workers = work_plan.num_workers
        print(f"  [ROUTER] {work_plan.recipe.name} → N={num_workers} ({work_plan.mode}) "
              f"difficulty={work_plan.difficulty_level}/5 seq={work_plan.sequence:.3f} "
              f"answer={work_plan.answer_type} source={work_plan.source}", file=sys.stderr)
    elif explicit_workers is not None:
        num_workers = explicit_workers
    elif skill_team:
        # Skill ships a team — default to the full team size (concurrency is
        # capped at 5 in the orchestrator; extra workers queue up).
        num_workers = len(skill_team["team"])
        print(f"  [INFO] Skill '{skill}' ships {num_workers} workers — using full team "
              f"(max 5 run concurrently, rest queue)", file=sys.stderr)
    elif mix:
        # Mixed team — default to the full team size so all 5 workers run.
        num_workers = len(defaults["team"])
        print(f"  [INFO] --mix with no --workers — using full team of {num_workers}",
              file=sys.stderr)
    else:
        num_workers = 3

    # Resolve model
    resolved_model: str | None = None
    if model:
        resolved_model = defaults["worker_models"].get(model, model)

    # Run the swarm
    result = orchestrate(
        goal=goal,
        num_workers=num_workers,
        model=resolved_model,
        mix=mix,
        json_mode=json_mode,
        top_angle=angle or "",
        team=defaults["team"],
        angles=defaults["angles"],
        default_worker=defaults["default_worker"],
        fallback_models=defaults["fallback_models"],
        config=loaded_config,
        synthesize=synthesize,
        synthesis_model=defaults["worker_models"].get("deepseek", "deepseek-v4-flash:cloud"),
        skill=skill,
        progress_callback=progress_callback,
        stream_callback=stream_callback,
        credible_domains=defaults["credible_domains"],
        retry_cfg=defaults["retry"],
        model_costs=defaults["model_costs"],
        ai_credibility=ai_credibility,
        report=report,
        work_plan=work_plan,
        cost=cost,
    )

    return result
