"""Orchestrator — spawns workers, manages scratchpad, collects results.

The orchestrator:
1. Creates a write-only scratchpad
2. Builds worker configs from team/angles
3. Preflight: analyzes question → assigns skills via LLM
4. Spawns workers (parallel or pipeline mode based on dependencies)
5. Collects results and scratchpad data
6. Destroys the scratchpad
"""

import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from .scratchpad import Scratchpad, set_scratchpad, get_scratchpad
from .worker import run_worker
from .synthesis import synthesize as run_synthesis
from .briefing import compose_strategies
from .preflight import analyze_question, build_worker_prompt
from .skills import get_skill_registry
from .llm import RunCost
from .credibility import ai_score_sources


def _get_tool_names_for_skill(skill_name: str) -> list[str]:
    """Get the tool names for a skill from the skill registry."""
    skill = get_skill_registry().get(skill_name)
    if skill is None:
        return []
    return list(skill.tools)


def _extract_file_path(goal: str) -> str | None:
    """Extract file path from [ATTACHED TYPE: /path/to/file] markers in goal."""
    match = re.search(r'\[ATTACHED [^\]]+: ([^\]]+)\]', goal)
    if match:
        return match.group(1).strip()
    return None


def _inject_file_prompt(prompt: str, tool_bundle: str, file_path: str | None) -> str:
    """Tell the worker about the file — let them use their tools to read it."""
    if file_path and tool_bundle in ("vision", "files", "code"):
        basename = os.path.basename(file_path)
        prompt += (
            f"\n\n### ATTACHED FILE\n"
            f"Path: {file_path}\n"
            f"Name: {basename}\n"
            f"You MUST use your available tools to read this file.\n"
            f"Do not guess the content. Do not write from memory. Use the tool.\n"
        )
    return prompt


DEGENERATE_MIN_CHARS = 500


def _worker_status(r: dict) -> str:
    """Classify a worker result.

    A worker can return status='ok' while having produced NO report — it burned
    its turns on tool calls and emitted only a preamble ("Let me check…"). That
    is silent data loss, not success: the run header still claims N workers and
    synthesis still reports "no worker contradicted another", which is vacuous
    when a worker said nothing. Flag it explicitly.
    """
    if r.get("status") != "ok":
        return "ERR"
    if len(r.get("response", "").strip()) < DEGENERATE_MIN_CHARS:
        return "DEGENERATE"
    return "OK"


def _run_workers_parallel(workers, goal, config, fallback_models, out, progress=None,
                          retry_cfg=None, cost=None, model_rates=None):
    """Run workers in parallel, capping concurrency at 5.

    Teams larger than 5 are queued: extra workers wait until a slot frees
    up (ThreadPoolExecutor handles the queue internally).
    """
    results = []
    max_concurrent = min(len(workers), 5)
    if len(workers) > max_concurrent:
        print(f"  [INFO] {len(workers)} workers — capping concurrency at 5, "
              f"{len(workers) - max_concurrent} queued", file=out)
    with ThreadPoolExecutor(max_workers=max_concurrent) as ex:
        futures = {
            ex.submit(run_worker, i + 1, goal, w["name"], w["model"],
                      w["angle"], w.get("prompt", ""),
                      config, fallback_models, w.get("tool_bundle", "default"),
                      progress, retry_cfg, cost, model_rates): i
            for i, w in enumerate(workers)
        }
        for f in as_completed(futures):
            r = f.result()
            results.append(r)
            ok = _worker_status(r)
            print(f"   [{ok}] {r['name']} ({r['model'].split(':')[0]}) — "
                  f"{r['duration_s']}s — bundle: {r.get('tool_bundle', 'default')} — "
                  f"{len(r['response'])} chars", file=out)
            if ok == "DEGENERATE":
                print(f"        ⚠️  {r['name']} returned no report "
                      f"(<{DEGENERATE_MIN_CHARS} chars) — it is counted as a worker "
                      f"but contributed nothing to synthesis.", file=out)
            if progress:
                progress("worker_done", r)
    results.sort(key=lambda x: x["worker_id"])
    return results


def _run_workers_pipeline(workers, depends_on, goal, config, fallback_models, out, progress=None,
                          retry_cfg=None, cost=None, model_rates=None):
    """Run workers sequentially, passing previous outputs down the chain."""
    results = []
    completed = {}
    remaining = list(range(len(workers)))

    while remaining:
        for i in list(remaining):
            dep = depends_on[i] if i < len(depends_on) else None
            if dep is None or dep in completed:
                w = workers[i]
                prompt = w["prompt"]

                # Inject previous worker's output if this worker depends on it
                if dep is not None and dep in completed:
                    dep_result = completed[dep]
                    dep_output = dep_result.get("response", "")
                    prompt += (
                        f"\n\n### PREVIOUS WORKER OUTPUT ({dep_result['name']}):\n"
                        f"{dep_output[:3000]}\n\n"
                        f"Use this data for your assigned task.\n"
                    )
                    w["prompt"] = prompt

                print(f"  ▶️  Running {w['name']} (bundle: {w['tool_bundle']}, depends_on: {dep})...", file=out)
                if progress:
                    progress("worker_start", {"worker_id": i + 1, "name": w["name"], "bundle": w.get("tool_bundle", "default")})
                r = run_worker(
                    i + 1, goal, w["name"], w["model"],
                    w["angle"], w["prompt"],
                    config, fallback_models, w.get("tool_bundle", "default"),
                    progress, retry_cfg, cost, model_rates,
                )
                results.append(r)
                completed[i] = r
                remaining.remove(i)
                ok = _worker_status(r)
                print(f"   [{ok}] {r['name']} ({r['model'].split(':')[0]}) — "
                      f"{r['duration_s']}s — bundle: {r.get('tool_bundle', 'default')} — "
                      f"{len(r['response'])} chars", file=out)
                if ok == "DEGENERATE":
                    print(f"        ⚠️  {r['name']} returned no report "
                          f"(<{DEGENERATE_MIN_CHARS} chars) — it is counted as a "
                          f"worker but contributed nothing to synthesis.", file=out)
                if progress:
                    progress("worker_done", r)

    results.sort(key=lambda x: x["worker_id"])
    return results


def orchestrate(goal: str, num_workers: int = 5, model: str | None = None,
                mix: bool = False, json_mode: bool = False,
                top_angle: str = "",
                team: list | None = None, angles: list | None = None,
                default_worker: str | None = None,
                fallback_models: list | None = None,
                config: dict | None = None,
                synthesize: bool = True,
                synthesis_model: str | None = None,
                skill: str | None = None,
                progress_callback=None,
                stream_callback=None,
                credible_domains: tuple = (".gov", ".edu", ".mil"),
                retry_cfg: dict | None = None,
                model_costs: dict | None = None,
                ai_credibility: bool = True,
                report: bool = False,
                work_plan=None,
                cost: RunCost | None = None) -> dict:
    """Run the swarm and return results with scratchpad data.

    Args:
        skill: If set, all workers use this skill's tool bundle and prompt
            body (overrides preflight skill assignment). Used by --skill.
        progress_callback: Optional callable(event, payload) receiving
            preflight_start, preflight_done, worker_start, worker_done,
            synthesis_start, synthesis_done, done events.
        stream_callback: Optional callable(chunk, phase) receiving streamed
            tokens from preflight and synthesis (phase in {"preflight",
            "synthesis"}).
        credible_domains: Domain suffixes that boost source credibility.
        retry_cfg: Optional {max_attempts, base_delay, max_delay} for LLM calls.
        model_costs: Optional {model_tag: {input_per_1k, output_per_1k}}.
        ai_credibility: If True, an LLM judge refines source credibility
            scores (Bayesian posterior of heuristic prior + LLM estimate).
        work_plan: Optional ``swarm.router.WorkPlan``. When present it is the
            single source of truth: it fixes skill/tools, worker count,
            execution mode, answer type, research mode, synthesis shape and the
            credibility flag, and the front-of-house model only writes briefs.
        cost: Optional ``RunCost`` accumulator shared with the caller, so the
            router and the briefing call land in the same accounting.
    """
    if team is None:
        team = []
    if angles is None:
        angles = []
    if fallback_models is None:
        fallback_models = []
    if progress_callback is None:
        progress_callback = lambda *_: None
    # Keep stream_callback as None when not provided so synthesis/preflight
    # use the non-streaming path (streaming is only enabled when a consumer
    # actually wants the tokens).
    if stream_callback is None:
        stream_callback = None

    cost = cost if cost is not None else RunCost()

    # Create the write-only scratchpad for raw findings
    sp = Scratchpad()
    set_scratchpad(sp)

    # Preflight: orchestrator analyzes the question and generates strategies
    print(f"  [PREFLIGHT] Analyzing question for strategy…", file=sys.stderr)
    progress_callback("preflight_start", {
        "goal": goal,
        "num_workers": num_workers,
        "recipe": work_plan.recipe.name if work_plan is not None else None,
    })
    preflight_model = synthesis_model or default_worker or "gpt-oss:120b-cloud"

    if work_plan is not None:
        # The router already decided the work order. One call, briefs only.
        num_workers = work_plan.num_workers
        strategies = compose_strategies(
            work_plan, model=preflight_model, config=config,
            stream_cb=stream_callback, retry_cfg=retry_cfg,
            cost=cost, model_rates=model_costs,
        )
        answer_type = work_plan.answer_type
        research_mode = work_plan.research_mode
        skill_assignments = [work_plan.skill] * num_workers
        execution_mode = work_plan.mode
        depends_on = list(work_plan.depends_on)
    else:
        preflight = analyze_question(goal, model=preflight_model, config=config,
                                     num_workers=num_workers, stream_cb=stream_callback,
                                     retry_cfg=retry_cfg, cost=cost, model_rates=model_costs)
        strategies = preflight["strategies"]
        answer_type = preflight["answer_type"]
        research_mode = preflight.get("research_mode", "objective")
        skill_assignments = preflight.get("skills", preflight.get("bundles", ["default"] * num_workers))
        execution_mode = preflight.get("mode", "parallel")
        depends_on = preflight.get("depends_on", [None] * num_workers)
    print(f"  [PREFLIGHT] Answer type: {answer_type} | Mode: {execution_mode} | Research mode: {research_mode} | {len(strategies)} strategies", file=sys.stderr)
    print(f"  [PREFLIGHT] Assigned skills: {', '.join(skill_assignments)}", file=sys.stderr)
    progress_callback("preflight_done", {
        "answer_type": answer_type,
        "research_mode": research_mode,
        "mode": execution_mode,
        "skills": skill_assignments,
        "depends_on": depends_on,
        "strategies": strategies,
        "num_workers": num_workers,
        "recipe": work_plan.recipe.name if work_plan is not None else None,
        "difficulty_level": work_plan.difficulty_level if work_plan is not None else None,
        "work_plan": work_plan.to_dict() if work_plan is not None else None,
    })
    if execution_mode == "pipeline":
        deps_str = ", ".join(str(d) if d is not None else "-" for d in depends_on)
        print(f"  [PREFLIGHT] Pipeline deps: {deps_str}", file=sys.stderr)
    file_path_in_goal = _extract_file_path(goal)
    if file_path_in_goal:
        print(f"  [PREFLIGHT] File attachment detected: {os.path.basename(file_path_in_goal)}", file=sys.stderr)

    # Build worker configs from preflight strategies
    workers = []
    for i in range(num_workers):
        strategy = strategies[i] if i < len(strategies) else strategies[0]
        tool_bundle = skill if skill else skill_assignments[i]
        tool_names = _get_tool_names_for_skill(tool_bundle)

        if mix and team:
            member = team[i % len(team)]
            w_model = member["model"]
            w_name = member["name"]
        else:
            w_model = model or default_worker or "gpt-oss:120b-cloud"
            w_name = f"Worker {i+1}"

        prompt = build_worker_prompt(goal, strategy, answer_type, w_name, tool_bundle=tool_bundle, research_mode=research_mode)
        if top_angle:
            prompt += f"\n\nADDITIONAL CONTEXT: {top_angle}"
        prompt = _inject_file_prompt(prompt, tool_bundle, file_path_in_goal)
        prompt += f"\n\nAVAILABLE TOOLS: {', '.join(tool_names)}\n"

        workers.append({
            "name": w_name,
            "model": w_model,
            "angle": strategy["search_plan"],
            "prompt": prompt,
            "tool_bundle": tool_bundle,
        })

    models_used = list(set(w["model"] for w in workers))
    out = sys.stderr if json_mode else sys.stdout
    print(f"\n{'─'*55}", file=out)
    print(f"  🐝 SWARM v2", file=out)
    print(f"  Workers: {num_workers} | Models: {', '.join(models_used)}", file=out)
    if mix:
        names = [f"{w['name']}({w['model'].split(':')[0]})" for w in workers]
        print(f"  Team: {', '.join(names)}", file=out)
    print(f"  Goal: {goal[:100]}", file=out)
    print(f"  Skills: {', '.join([skill] * num_workers) if skill else ', '.join(skill_assignments)}", file=out)
    if execution_mode == "pipeline":
        print(f"  Mode: pipeline 🔗", file=out)
    else:
        print(f"  Mode: parallel ⚡", file=out)
    print(f"{'─'*55}\n", file=out)

    # Execute workers in the right mode
    if execution_mode == "pipeline":
        results = _run_workers_pipeline(workers, depends_on, goal, config, fallback_models, out, progress_callback,
                                        retry_cfg, cost, model_costs)
    else:
        results = _run_workers_parallel(workers, goal, config, fallback_models, out, progress_callback,
                                        retry_cfg, cost, model_costs)

    # Surface worker errors to the end user
    errored = [r for r in results if r.get("status") != "ok"]
    if errored:
        names = ", ".join(f"{r['name']} ({r['model'].split(':')[0]})" for r in errored)
        print(f"  ⚠️  {len(errored)}/{len(results)} workers errored: {names}", file=out)
        print(f"     Synthesis will use only the {len(results) - len(errored)} successful worker outputs.", file=out)

    # Collect scratchpad summary. Credibility scoring is a research concern;
    # a recipe that declares credibility=False (e.g. code review) skips it, so
    # its report cannot imply sourced claims it never made.
    credibility_on = work_plan.credibility if work_plan is not None else True
    if credibility_on:
        sp.score_sources(credible_domains=credible_domains)
    scratch_summary = sp.get_summary()
    scratch_findings = sp.get_all_findings()
    scratch_sources = sp.get_all_sources()
    top_sources = sp.top_sources(limit=20, credible_domains=credible_domains) if credibility_on else []
    for src in top_sources:
        src["findings"] = [f[2] for f in sp.findings_for_source(src["url"])]

    # ─── Honest worker accounting ───
    # "Workers: 5" is a claim about how many were SPAWNED, not how many reported.
    # A degenerate worker (<500 chars) contributed nothing to synthesis, so the
    # contributed count is what the report should lead with.
    degenerate = [r for r in results if _worker_status(r) == "DEGENERATE"]
    errored = [r for r in results if r.get("status") != "ok"]
    reportable = len(results) - len(degenerate) - len(errored)
    print(f"  Workers: {num_workers} spawned | {reportable} reported | "
          f"{len(degenerate)} degenerate | {len(errored)} errored", file=out)
    if degenerate:
        print(f"  ⚠️  {len(degenerate)} worker(s) returned no report: "
              f"{', '.join(r['name'] for r in degenerate)} — synthesis ran on "
              f"{reportable} of {num_workers} sources of evidence.", file=out)

    # ─── AI-based probabilistic credibility: an LLM judge refines the heuristic
    # prior into a Bayesian posterior. Falls back to the prior on failure.
    credibility_meta = {}
    if credibility_on and ai_credibility and top_sources:
        judge_model = synthesis_model or default_worker or "gpt-oss:120b-cloud"
        print(f"  🧠 AI credibility judge scoring {len(top_sources)} sources "
              f"(model: {judge_model.split(':')[0]})...", file=out)
        posteriors = ai_score_sources(
            top_sources,
            model=judge_model,
            config=config,
            retry_cfg=retry_cfg,
            cost=cost,
            model_rates=model_costs,
        )
        for src in top_sources:
            meta = posteriors.get(src["url"], {})
            src["credibility"] = meta.get("posterior", src["credibility"])
            src["credibility_prior"] = meta.get("prior")
            src["llm_probability"] = meta.get("llm_probability")
            src["llm_confidence"] = meta.get("confidence")
            src["credibility_reason"] = meta.get("reason", "")
            credibility_meta[src["url"]] = meta
        # Re-rank by posterior
        top_sources.sort(key=lambda s: s["credibility"], reverse=True)

    sp.close()
    set_scratchpad(None)

    # Per-recipe synthesis shape: ``cited_answer`` (default),
    # ``prioritized_review`` for review-style work, or ``none`` to skip.
    synthesis_shape = work_plan.synthesis_shape if work_plan is not None else "cited_answer"

    result = {
        "goal": goal,
        "num_workers": num_workers,
        "models": models_used,
        "research_mode": research_mode,
        "wall_time_s": round(sum(r["duration_s"] for r in results), 1),
        "workers": results,
        # The work order, when the router produced one. ``artifact`` and
        # ``synthesis_shape`` are hints the CLI renderer and synthesis read.
        "work_plan": work_plan.to_dict() if work_plan is not None else None,
        "recipe": work_plan.recipe.name if work_plan is not None else None,
        "artifact": work_plan.artifact if work_plan is not None else "research_md",
        "synthesis_shape": synthesis_shape,
        "credibility_scored": credibility_on,
        "scratchpad": {
            "summary": scratch_summary,
            "findings": scratch_findings,
            "sources": scratch_sources,
            "top_sources": top_sources,
        },
        "credibility": credibility_meta,
    }

    # ─── Orchestrator synthesis: the boss reads the room ───
    if synthesize and synthesis_shape != "none":
        syn_model = synthesis_model or (default_worker or "gpt-oss:120b-cloud")
        print(f"\n  🎯 Orchestrator synthesizing... (model: {syn_model.split(':')[0]})", file=out)
        progress_callback("synthesis_start", {"model": syn_model})
        syn_start = time.time()
        syn = run_synthesis(
            goal, result, model=syn_model, config=config,
            credible_domains=credible_domains,
            stream_cb=stream_callback,
            report=report,
            synthesis_shape=synthesis_shape,
        )
        syn_elapsed = round(time.time() - syn_start, 1)
        synthesis_text = syn["synthesis"]
        result["synthesis"] = synthesis_text
        result["synthesis_model"] = syn_model
        result["synthesis_time_s"] = syn_elapsed
        result["citations"] = syn["citations"]
        result["sources_used"] = syn["sources_used"]
        result["sources_total"] = syn["sources_total"]
        if not synthesis_text.startswith("[Synthesis error"):
            print(f"  ✅ Orchestrator synthesis done ({syn_elapsed}s, {len(synthesis_text)} chars, "
                  f"{syn['sources_used']}/{syn['sources_total']} sources cited)", file=out)
        else:
            print(f"  ⚠️  Orchestrator synthesis failed ({syn_elapsed}s)", file=out)
        progress_callback("synthesis_done", {
            "model": syn_model,
            "chars": len(synthesis_text),
            "time_s": syn_elapsed,
            "ok": not synthesis_text.startswith("[Synthesis error"),
            "sources_used": syn["sources_used"],
            "sources_total": syn["sources_total"],
        })
    else:
        result["synthesis"] = ""
        result["synthesis_model"] = ""
        result["synthesis_time_s"] = 0
        result["citations"] = []
        result["sources_used"] = 0
        result["sources_total"] = 0

    result["cost"] = cost.to_dict()
    progress_callback("done", result)
    return result