# System One preflight router — architecture

> **Design proposal, 2026-11-30. Not implemented.**
> The executable plan is the `systemone-preflight-router` todo ledger (8 dated
> items); verification commands and file-level checks live there, not here.
> Step 1 must append the verified cloud tag and one real two-question response
> to this file before it is complete.

## The idea in one line

A coffee shop with a small fixed menu. Clef picks the **recipe** (skill/tools)
from a few fixed work types and **scores difficulty** (batch size = N workers).
One `/v1/systemone` call, no LLM before the workers. A front-of-house LLM then
briefs exactly N workers from the frozen recipe.

**Transport note:** System One models use Ollama's `/v1/systemone`, **not**
`/v1/chat/completions`. The request is `{model, state, questions}`; there are no
messages, tools, streaming, or generation controls. `swarm/llm.py::call_llm`
cannot serve it — hence the separate stdlib client `swarm/systemone.py`.

## Cast

| Coffee shop | In the repo |
| --- | --- |
| Small fixed menu | `WORK_MENU` in `swarm/router.py` — a few recipe templates |
| Customer's order | `goal`, sent as `state` |
| Cashier (Clef) | one `choice` + one `score` question |
| Recipe card | the frozen `WorkPlan` template |
| Batch size | `N`, from difficulty |
| Front-of-house ("alright, this is your work") | `compose_strategies()` — LLM writes strategies only |
| Baristas | the N workers |
| Receipt | `output.md` / `--report` with the work-set section |

## Overview

```text
  GOAL (state) ──────────────┐
                             ▼
  WORK_MENU ──criteria──► ┌──────────────────────────────────────────┐
  fixed recipes          │  /v1/systemone  ·  clef:27b-cloud          │
                         │  ONE call, TWO typed questions:             │
                         │    choice → work_type  (which recipe)       │
                         │    score  → difficulty (0..4, not int)      │
                         └──────────────────┬─────────────────────────┘
                                            ▼
                         ┌──────────────────────────────────────────┐
                         │  WorkPlan                                │
                         │    recipe ....... FIXED (by the task)     │
                         │    N ............ DYNAMIC (difficulty)    │
                         │    clamp(round(score)+1, n_min..n_max)    │
                         └───┬──────────────┬──────────────┬────────┘
                             │              │              │
                             ▼              ▼              ▼
                  compose_briefing  compose_strategies  preflight_done
                  first N angles    LLM, front-of-house  TUI / MCP
                             │      "here's your work"
                             └──────┬───────┘
                                    ▼
                        ┌───────────────────────────┐
                        │ N workers                 │
                        │ parallel | pipeline       │
                        └───────────┬───────────────┘
                                    ▼
        scratchpad → dedup + credibility → synthesis → output.md / --report
```

## Stage 1 — Decide (one HTTP call)

```mermaid
flowchart TB
    G["Goal<br/>state"]:::input
    M["WORK_MENU<br/>fixed recipes"]:::store
    R["swarm/router.py<br/>build 2 typed questions"]:::step
    S["swarm/systemone.py<br/>POST /v1/systemone"]:::api
    A["answers<br/>choice + score + confidence"]:::step
    P["WorkPlan<br/>recipe + N + goal"]:::focal

    G --> R
    M --> R
    R -->|2 questions| S
    S --> A
    A --> P

    classDef input fill:#e8f0fe,stroke:#4a72c4,color:#2d3142;
    classDef store fill:#f3eef8,stroke:#8b6fb0,color:#2d3142;
    classDef step fill:#eef1f6,stroke:#8892a6,color:#2d3142;
    classDef api fill:#e6f4f1,stroke:#3e8f80,color:#2d3142;
    classDef focal fill:#fde9e2,stroke:#bf4520,color:#2d3142;
```

## Stage 2 — Compose, execute, deliver

```mermaid
flowchart TB
    P["WorkPlan<br/>recipe FIXED + N DYNAMIC"]:::focal
    B["compose_briefing<br/>first N angles"]:::step
    F["compose_strategies · LLM<br/>here's your work"]:::step
    W["N workers<br/>parallel or pipeline"]:::step
    E["preflight_done<br/>TUI / MCP"]:::step
    SP["scratchpad<br/>dedup + credibility"]:::store
    SY["synthesis<br/>numbered citations + Sources"]:::step
    O["output.md / --report<br/>work-set briefing"]:::focal

    P --> B
    B --> W
    P --> F
    F --> W
    P --> E
    W --> SP
    SP --> SY
    SY --> O
    P -.->|recipe + N| SY

    classDef store fill:#f3eef8,stroke:#8b6fb0,color:#2d3142;
    classDef step fill:#eef1f6,stroke:#8892a6,color:#2d3142;
    classDef focal fill:#fde9e2,stroke:#bf4520,color:#2d3142;
```

## The decision contract

| Question | Type | Input | Output | WorkPlan field |
| --- | --- | --- | --- | --- |
| `work_type` | `choice` | `criteria` = recipe names → descriptions | `choice`, `probabilities`, `confidence` | `recipe` (frozen) |
| `difficulty` | `score` | 5 ordered criteria (the existing 1–5 rubric from `swarm/complexity.py`) | `score` 0..4, `legend`, `probabilities`, `confidence` | `N` (dynamic) |

`score` is a probability-weighted average over criterion indices, **not** an
integer and not normalized to 0–1. Round it, map 0..4 → 1..5, then clamp into
the recipe's `n_min`/`n_max`. Answers are scored independently against the same
`state`; they are not chained.

## The briefing layer (`swarm/briefing.py`)

Two layers, split on purpose:

| Layer | Model call | Guarantee |
| --- | --- | --- |
| `compose_briefing(plan)` | none | exactly N briefs; angles are the recipe's first N, verbatim |
| `compose_strategies(plan, model=…)` | one `call_llm` (`prompts/strategies.md`) | the model refines each brief; the plan still wins on every count |

`_reconcile()` imposes the work order after parsing, so a model that overreaches
is ignored rather than obeyed:

- **exactly `plan.num_workers`** strategies — a 5-entry reply to a 2-worker plan
yields 2, never 5;
- **`angle` always comes from the recipe**, never the model's invention;
- `worker_name` is always `Worker <n>`;
- any `bundle` / `skill` / `tools` / `mode` key the model emits is **dropped** —
it cannot reassign the team;
- a model or JSON failure returns `compose_briefing(plan)` unchanged, so a dead
briefing degrades to a generic plan instead of aborting the run.

Live verification (5 plans, `deepseek-v4.1-flash:cloud`): 2/2, 3/3, 4/4, 5/5,
5/5 briefs refined beyond the generic fallback; ~1.2–2.1k tokens per briefing.

### Lesson: the output cap silently ate paid replies

`max_tokens=2048` truncated a **3-worker** batch mid-string inside Worker 3's
`search_plan`, producing invalid JSON — which `_extract_json` rejected, so the
run fell back to generic briefs *after paying for the call*. Raising to 4096
still truncated a **5-worker** batch. The fix was threefold: **omit
`max_tokens` entirely** (a budget is a guess; the server's own default applies,
measured at 6115 tokens with `finish_reason: "stop"`), a brevity rule in the
prompt (~60 words per plan), and a `_salvage_strategies()` last resort that
recovers every **complete** flat entry from a truncated reply. Result: 5/5
refined, and total tokens for the five-run sweep dropped from 4771 to 2132 for
the 5-worker case alone.

## Fixed / dynamic / removed

| | What | Where |
| --- | --- | --- |
| **FIXED** by the task | skill, tools, team pool, mode, `depends_on`, `research_mode`, `answer_type`, ordered 5-angle pool | recipe in `WORK_MENU` |
| **DYNAMIC** by difficulty | `num_workers` (N) | `score` → clamp(`n_min`, `n_max`) |
| **REMOVED** | `estimate_complexity()` LLM call, `analyze_question()` decision-making | `swarm/complexity.py`, `runner.py` `--auto` branch |
| **RETAINED, narrowed** | LLM preflight → strategies only (`search_plan`, `verification_hint`) | `compose_strategies()` |

A wrong difficulty judgment can change **how many** workers run, but never
**which tools** they get. That is the point of freezing the recipe.

## Before → after

| | Today | With the router |
| --- | --- | --- |
| Pre-worker LLM calls | 2 (`estimate_complexity` + `analyze_question`) | 0 — one `/v1/systemone` call |
| Skill / tools | LLM picks per worker; `--skill` overrides | fixed by recipe |
| Worker count | `--workers`, `--auto` LLM, or team size | difficulty score clamped to recipe range |
| Plan artifact | none — free-form `strategies` dict | one `WorkPlan`, source of truth |
| LLM's job | classify + assign + write strategies | write strategies only |
| Auditability | "the LLM decided" | "recipe X ordered, difficulty → N" |

## Still open

- **Menu contents and `n_min`/`n_max` defaults** — proposed in step 3 of the
  ledger (quick-lookup, standard-research, fact-check, code-review,
  data-pipeline, debate, house-blend). Not yet confirmed.
- **`confidence` is distribution concentration** (`1 - H(p)/ln(N)`), not
  calibrated correctness. Telemetry only; must not become an automatic
  LLM-fallback gate. **Observed:** a `code_review` goal scored recipe
  confidence 0.9614 while difficulty confidence was only 0.1544 — the recipe
  was certain and the difficulty genuinely ambiguous, which is exactly why
  confidence must not drive a fallback.
- **Cloud preconditions (now verified on this box, see below):** Ollama
  >= 0.40.5 for cloud System One models (>= 0.35.0 local), paid plan / usage
  credits, 65,536-token context, 13 MiB request, 64 questions max. 401/402 are
  real failure modes.
- No low-confidence fallback path was chosen; this is a single-path design.

## Verified: `/v1/systemone` on this box (2026-11-30)

Probed with throwaway scripts before writing any code. Everything the router
needs works.

**Environment:** Ollama `0.40.17`, daemon at `127.0.0.1:11434`, tag
`clef:27b-cloud` (alias `clef:cloud` returns identical results). Endpoint is
`http://localhost:11434/v1/systemone`. Latency **0.27–0.41 s** per call.

**Both axes move independently** (the whole design depends on this):

| Goal | `work_type` (confidence) | `difficulty` score → 1-5 | diff. conf. |
| --- | --- | --- | --- |
| What is the capital of France? | `quick_lookup` (0.84) | 0.030 → **1** | 0.97 |
| Impact of quantum computing on cryptography | `standard_research` (0.48) | 2.100 → **3** | 0.70 |
| Review a Python file for bugs/security/style | `code_review` (0.96) | 2.015 → **3** | 0.15 |
| Is the industrial revolution a disaster for humanity? | `debate` (0.51) | 2.965 → **4** | 0.70 |
| Philosophical implications of machine consciousness? | `debate` (0.28) | 3.912 → **5** | 0.84 |

Difficulty spans the full 1–5 range and tracks the rubric. Recipe selection is
decisive for clear tasks and appropriately uncertain for the philosophy goal
(`debate` 0.465 vs `standard_research` 0.393) — the one genuinely ambiguous
case.

**One real response** (France, verbatim shape):

```json
{
  "answers": {
    "work_type": {
      "type": "choice", "choice": "quick_lookup",
      "probabilities": {"quick_lookup": 0.9274, "fact_check": 0.037, "house_blend": 0.0149, "...": 0.0},
      "confidence": 0.8388
    },
    "difficulty": {
      "type": "score", "score": 0.0295,
      "legend": {"0": "Simple fact lookup ...", "4": "Deep philosophical ..."},
      "probabilities": {"0": 0.987, "1": 0.0039, "2": 0.0038, "3": 0.003, "4": 0.0022},
      "confidence": 0.9678
    }
  },
  "usage": {"input_tokens": 536, "output_tokens": 0}
}
```

### Gotchas the client must handle

1. **`score` is fractional, never an integer.** `round(score) + 1` maps 0..4 →
   1..5, but Python's `round()` is banker's rounding (`round(2.5) == 2`,
   `round(3.5) == 4`), so midpoints flip inconsistently. Use
   `math.floor(score + 0.5) + 1`.
2. **`usage.output_tokens` is always `0`.** Scoring happens internally, so a
   router call costs input tokens only (~535 per call). Do not divide by output
   tokens in cost math.
3. **`state` may be an object, not just a string.** Passing
   `{goal, file, code}` worked and still routed correctly (`code_review`,
   difficulty 1.49) — the router can show Clef the actual code/file names.
4. **`base_url` already ends in `/v1`** (`swarm_config.json`:
   `http://localhost:11434/v1`). Append `/systemone`, not `/v1/systemone`.
   Normalize defensively if a user sets a bare host.
5. **Error shape is HTTP 400/404 with `{"error": "... (ref: <uuid>)"}`** —
   e.g. `score criteria must contain 2–10 levels`, `choice criteria must
   contain 2–255 options`, `model 'x' not found`. Surface `error` verbatim; the
   `ref` is useful for Ollama support.
6. **Criteria limits are hard:** `score` 2–10 levels (5 is right for the rubric),
   `choice` 2–255 options (7 menu items is fine).
7. **The `score` is not repeatable.** The same goal ("Impact of quantum
   computing on cryptography") returned **2.0998** on one call and **2.6692** on
   another — one level apart. Treat a single call's score as a sample, not a
   constant: tests must assert a *range* (and that N is inside the recipe's
   `n_min`/`n_max`), never an exact N. A live smoke test comparing two goals
   still works because the axes differ by more than the noise.

### Client built against these findings

`swarm/systemone.py` implements `systemone_decide(state, questions, *, model,
config, timeout, retry_cfg, cost, model_rates) -> (answers, usage)`, plus
`choice_question` / `score_question` / `noul_question` builders that validate
limits locally (so a bad schema fails before HTTP), `score_level()` doing
`floor(score + 0.5)` with clamping, `systemone_url()` handling both
`/v1`-suffixed and bare bases, and `SystemOneError` carrying `status` + `ref`.
It reuses `llm.py`'s `_retry_policy` / `_should_retry` / `_backoff_delay`, keeps
the core stdlib-only, and refuses non-HTTP URL schemes before opening a socket.
Cost accounting records input tokens only (`output_tokens` is always 0).

## Verified across workloads (2026-11-30)

Thirteen goals spanning the repo's own chaos-monkey strings, both benchmark
questions, and one synthetic goal per recipe. One Clef call each, **4.3 s** total.

| Workload | Recipe | N | Mode | Lvl | seq | Artifact |
| --- | --- | --- | --- | --- | --- | --- |
| `test` (meaningless) | house_blend | 2 | parallel | 2 | 0.215 | research_md |
| What is 2+2? | quick_lookup | 1 | parallel | 1 | 0.204 | research_md |
| Speed of light | quick_lookup | 1 | parallel | 1 | 0.079 | research_md |
| Emoji / Japanese | standard_research | 2 | parallel | 2 | 0.219 | research_md |
| SQL-injection string | standard_research | 2 | parallel | 2 | 0.289 | research_md |
| Long rare-earth report | standard_research | 4 | parallel | 4 | 0.186 | research_md |
| Capital of France | quick_lookup | 1 | parallel | 1 | 0.077 | research_md |
| Industrial-revolution claim | debate | 4 | parallel | 4 | 0.175 | research_md |
| Quantum vs cryptography | standard_research | 3 | parallel | 3 | 0.238 | research_md |
| Review a Python file | code_review | 3 | pipeline | 3 | 0.869 | review_findings |
| Tokyo doubling (chained) | data_pipeline | 3 | pipeline | 3 | 0.953 | analysis_md |
| Read a CSV and chart | data_pipeline | 2 | pipeline | 2 | 0.940 | analysis_md |
| 2024 Nobel in Physics | quick_lookup | 1 | parallel | 1 | 0.110 | research_md |

What this shows:

- **Five distinct recipes** were selected, not one default, and `N` ranged 1–4
  with difficulty.
- **The thermometer separates cleanly**: every `parallel` decision had
  `seq ≤ 0.289`, every `pipeline` decision `seq ≥ 0.869`. `0.667` sits in an
  empty band in this sample.
- **Adversarial input is handled as content, not failure.** A SQL-injection
  string and an emoji/unicode goal both routed to `standard_research`; the
  meaningless `test` fell to `house_blend`. Empty and malformed input are
  rejected before routing ever happens.
- **`noul` is wording-sensitive.** "…and then write the corrected version"
  returned `seq 0.869` (pipeline); the near-identical "…and then say what you
  would fix" returned `0.436` (parallel) on a different call. Same class of
  work, different mode — a deliberate consequence of thresholding one
  probabilistic signal, and the reason the mode is a *hint*, not a guarantee.

### Delivery verified per recipe (live, not mocked)

| Recipe | Artifact written | Citations |
| --- | --- | --- |
| standard_research | `swarm_*.md` | `## Sources` + 11/20 `[N]` |
| code_review | `review_*.md` | **none** — SEV1–SEV4 table only |
| data_pipeline | `report_*.md` | none (skill has no web tool, so 0 sources) |

The `code_review` run also demonstrated the loop closing: it read
`swarm/renderers.py` and flagged a **stale docstring** in that very file, which
was then corrected.

### The real limiter is not the router

Across three full runs, **one or two of three workers** burned all five tool
rounds and emitted only a preamble (<500 chars), so synthesis ran on fewer
sources than the header advertises. The router's decisions were correct every
time; worker completion is the weak link.

## Open: should Clef decide the execution mode?

Undecided (2026-11-30). Material for the decision, from the wire and the code.

### The `noul` signal is clean (verified)

| Goal | `noul` = P(true) | truth |
| --- | --- | --- |
| Review this file: bugs, security, style | 0.1981 | independent |
| What is the capital of France? | 0.0215 | independent |
| Find Tokyo's population, then compute doubling | 0.9710 | chained |
| Read results.csv, then compute YoY growth | 0.9830 | chained |
| Read the numbers in this chart, then sum them | 0.9222 | chained |

Separated 0.02–0.20 vs 0.92–0.98 — far sharper than the difficulty score.
**Trap:** `noul` is a float probability, not a boolean, and the answer carries
only `{"type", "noul"}` — no `probabilities`, no `confidence`. So
`bool(answer["noul"])` is wrong (`bool(0.1981) is True`); it must be `> 0.5`.

### What `pipeline` actually costs today (read from the code)

`_run_workers_pipeline` is a plain `for` loop calling `run_worker` inline —
**fully serial, every worker one at a time**, regardless of `depends_on`.
Concurrency exists only in `_run_workers_parallel` (`ThreadPoolExecutor`, capped
at 5). Other constraints in the runner:

- `depends_on[i]` is **one parent int**, not a list. **Fan-in is not
expressible** ("depends on 0 and 1"); a list would break `dep in completed`.
  The graph vocabulary is linear chain, fan-out from one root, or a forest.
- The previous worker's output is injected **truncated to 3000 chars**.
- The runner **mutates** `w["prompt"]` when injecting.

So the false-positive cost is **~N× wall time** (5 workers → roughly 5× slower),
not a mild slowdown. It is still *correct* — just serial and context-polluted.
The false-negative cost (parallel on a chained task) is a worker computing on
data it never received, i.e. fabricated numbers.

### The three framings

| Framing | What changes | Cost / risk |
| --- | --- | --- |
| Recipe owns mode (today) | nothing | chained tasks inside a parallel recipe stay parallel — the status quo risk |
| Recipe `mode_policy` + one-way gate | a `noul > 0.5` upgrade for `flexible` recipes via a linear-chain template | bounded by policy, symmetric with `n_min`/`n_max`; needs the chain template decided |
| Clef decides freely | mode + deps from the model | can serialize independent lenses (~N× wall time) or parallelize a chain |

`mode_policy` bounds flow exactly the way `n_min`/`n_max` bounds N — one guardrail
for size, one for shape.

**Decided and implemented (2026-11-30):** a one-way upgrade at
`SEQUENCE_THRESHOLD = 0.667` — if `sequence > 0.667` a **parallel** recipe runs
as a pipeline over a **strict linear chain** (`depends_on = (None, 0, 1, …)`).
Never the reverse: a pipeline recipe downgraded to parallel loses its chain and
downstream workers would compute on data they never received. The threshold is
checked as a float (`noul` is a probability, not a boolean).

Live behaviour of `route()` on this box (7 recipes, `clef:27b-cloud`):

| Goal | recipe | N | mode | seq |
| --- | --- | --- | --- | --- |
| What is the capital of France? | `quick_lookup` | 1 | parallel | 0.077 |
| Impact of quantum computing on cryptography | `standard_research` | 3 | parallel | 0.168 |
| Review this Python file for bugs/security/style | `code_review` | 3 | parallel | 0.230 |
| Is the industrial revolution a disaster for humanity? | `debate` | 4 | parallel | 0.228 |
| Find Tokyo's population, then compute doubling | `data_pipeline` | 2 | pipeline | 0.960 |
| Read results.csv, then compute YoY growth | `data_pipeline` | 2 | pipeline | 0.969 |
| Review this file **and then write the corrected version** | `code_review` | 3 | **pipeline** | 0.869 |
| Research solid-state batteries, **then** estimate price parity | `standard_research` | 4 | **pipeline** | 0.774 |
| Compare three vector DBs, **then** recommend one | `standard_research` | 3 | **pipeline** | 0.712 |
| Is nuclear power safe? **Then explain** waste storage | `standard_research` | 4 | parallel | 0.322 |

Note the last two rows: "then **recommend**" flipped (0.714) while "then
**explain**" did not (0.322). The threshold separates dependent chaining from
merely additive follow-ups — the subtle distinction it needs to make.

### Limitation found while testing: the flip keeps the parallel angles

Upgrading to pipeline changes **control flow but not the angle pool**. A
`code_review` batch flipped by "then write the corrected version" still pipes
`correctness → security → performance`, so the third worker reviews performance
instead of writing the fix. The chain passes context down correctly, but the
lenses were designed for parallel use.

Minimal fix if it bites: an optional per-recipe `chain_angles` pool used only
when the mode was upgraded (e.g. `code_review`: `correctness → security →
fix`). Tracked in the ledger; not implemented.

## Decided: the delivery contract

Both diagrams above end in `output.md / --report`, but the menu mixes research
recipes with code recipes. The gap they expose: `__main__.py` unconditionally
calls `save_report()` / `save_markdown()`, `prompts/synthesis.md` always asks for
`[N]` citations against a "Numbered Sources" list, and `orchestrator.py` always
runs `score_sources()` plus the AI credibility judge — for every recipe. There
is no git / worktree / PR machinery anywhere in `swarm/`; the code tools are
read-only, and `code-review-swarm/SKILL.md` documents a prioritized review the
pipeline never produces.

**Decisions (2026-11-30):**

1. **A code recipe delivers prioritized findings** — a SEV1-SEV4 style review
   table as `.md` / JSON. No new tools, no git writes. `code-review` is a
   *review* recipe, not a *change* recipe. The worktree / PR idea is parked as a
   future `code-change` recipe that would **emit a work order** (`plan.md` +
   patch + `git worktree add` commands + PR body) and never execute it.
2. **The contract lives in the recipe as a default hint.** The result dict
   stays the canonical primitive; `artifact` and `synthesis_shape` are defaults
   on each recipe and renderers are pluggable (`--format` / consumer override).
   Git isolation can be rewritten later without touching the router.
3. **Synthesis and citations are per-recipe.** Each recipe declares
   `synthesis_shape` (`cited_answer` / `prioritized_review` / `none`) and whether
   `score_sources()`, the AI credibility judge, `[N]` citations and `## Sources`
   run. This fixes the `code-review-swarm` intent/implementation mismatch.

Proposed defaults (the menu itself is still unconfirmed — see step 3):

| Recipe | `artifact` hint | `synthesis_shape` | credibility / citations |
| --- | --- | --- | --- |
| quick-lookup, standard-research, fact-check, debate, house-blend | `research_md` | `cited_answer` | on |
| data-pipeline | `analysis_md` | `cited_answer` | on |
| code-review | `review_findings` | `prioritized_review` | **off** |
| code-change (deferred) | `worktree_spec` | `change_plan` | **off** — spec emitted, never executed |

Delivery becomes a **second deterministic router**: an emitter registry keyed on
`plan.artifact`, symmetric with the Clef router at the front — decide → work →
deliver. The swarm never commits, pushes, or opens a PR; that is the standing
git protocol.

## Sources

- https://ollama.com/library/clef — 27B Cloudflare decision model, fine-tuned from Qwen3.8-27B; tags `clef:27b-cloud`, `clef:cloud`
- https://ollama.com/library/clef-flash — 9B, ~5× faster latency-critical alternative
- https://docs.ollama.com/api/systemone.md — System One OpenAPI spec (`choice`, `noul`, `score`; response `answers` + `usage`)
