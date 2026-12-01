# Model defaults & the `max_tokens` problem — ADR

> **Status: IMPLEMENTED 2026-11-30** (omit path + registry). One packaging step
> remains blocked: `pyproject.toml` is outside this mode's write surface, so
> `models.toml` is not yet in `package-data` (see Gotcha 1 — the loader degrades
> safely until it is).
> Plan ledger: `model-defaults-registry` (#13–#17). This file is a design note,
> not a ledger — the dated steps and their checks live in the todo list.
>
> **Decisions:** (1) **Omit + TOML registry** — the `SAFETY_CAP` /
> `MODEL_MAX_OUTPUT` baseline IS up for replacement; omitting `max_tokens`
> becomes the primitive, with a declarative `swarm/models.toml` as optional
> composition. (2) **Validate at load, else omit** — a new row is checked
> against a typed schema and fails fast on a typo; an unknown tag has no row
> and simply omits the key, so no guess is ever needed. (3) **Narrow scope** —
> the registry owns model fact only; aliases, team and providers stay in JSON.

## What shipped

| Piece | Where |
| --- | --- |
| `max_tokens_param()` — the omit/budget/ceiling seam | `swarm/llm.py` |
| Both transports use it | `_call_native`, `_call_via_litellm` |
| Registry | `swarm/models.toml` (12 rows) |
| Loader + schema validation | `swarm/model_registry.py` |
| Guessed budgets removed from 5 callers | briefing, preflight, credibility, worker, vision |
| Legitimate budget kept | `complexity.py` (`max_tokens=200`) |
| Retired | `SAFETY_CAP`, `DEFAULT_MAX_OUTPUT` |

`rg -n max_tokens swarm/ | grep -v llm.py` returns exactly one line — the 200 in
`complexity.py`. Every other long-answer call now omits the key.

Live, after the change: 5 plans refined 2/2, 3/3, 4/4, 5/5, 5/5 with **no cap at
all**, and token use fell further (5-worker standard 2132 → 1565).

## The question

Can we stop specifying `max_tokens` and let the model's own default hold — with
model facts declared in a TOML/YAML file that is read (and validated) when a
new model appears?

## What the code does today

`swarm/llm.py` **always** puts the key in the payload. There is no
"let the server decide" path:

| Site | Behaviour |
| --- | --- |
| `llm.py:270` (`_call_native`) | `"max_tokens": clamp_max_tokens(model, max_tokens)` — always present |
| `llm.py:392` (`_call_via_litellm`) | same, always present |
| `llm.py:65` | `clamp_max_tokens(model, None)` → `min(131072, ceiling)` |
| `llm.py:205` | docstring still says `None` applies a **32768** cap — stale; code says 131072 |
| `tests/test_llm.py:174` | asserts 32768 — the one pre-existing suite failure |

So **`None` does not mean "no cap"** here. It means "send `131072` (or the
clamped ceiling)". Both the truncation bug and the HTTP-400 bug come from the
key being present with a guessed value.

`MODEL_MAX_OUTPUT` + `_learned_ceiling` / `_record_ceiling` exist because a cap
*above* a model's ceiling is a hard 400 that produces nothing. That machinery
is only necessary because the code sends a cap in the first place.

## Evidence: omission works on this box

Live probe, `POST /v1/chat/completions` with **no `max_tokens` key at all**:

```text
model: deepseek-v4.1-flash:cloud
prompt: "Write a 300-word essay about the sea."
finish_reason: stop          <- natural stop, NOT "length"
completion_tokens: 524
```

A second, bounded probe settled the **default ceiling** — the one open
empirical question (`/api/show` exposes no `num_predict` for cloud models; only
`deepseek_v41.context_length: 1048576`):

```text
prompt: "...at least 3500 words about the history of mathematics..."
finish_reason: stop
completion_tokens: 6115
chars: 29142 / words: 4141
```

6115 tokens, natural stop, no truncation. The server's default is comfortably
above the 2048/4096 budgets that broke the briefing. This does **not** prove it
is unlimited, only that it is far above any budget this repo needs for a long
answer — which is all the omit-by-default decision requires.

Ollama 0.40.17 used its own default and let the model finish. By construction,
a server cannot exceed its own default either, so omitting also removes the
HTTP-400 ceiling problem — the self-heal table becomes unnecessary on the
default path.

### The truncation came from callers guessing small budgets

| Caller | `max_tokens` | Intent |
| --- | --- | --- |
| `briefing.py:239` | 8192 (was 2048) | long batch of briefs |
| `preflight.py:70` | 2048 | long JSON with N strategies |
| `credibility.py:165` | 2048 | long JSON of source scores |
| `worker.py:188` | 8192 | fallback report |
| `tools/vision.py:85` | 1024 | image description |
| `complexity.py:39` | 200 | **one digit** — a legitimate budget |
| `synthesis.py:161` | *(omitted → 131072)* | long report |

`2048` truncated a 3-worker briefing mid-JSON and `4096` still truncated a
5-worker batch — the run fell back to generic briefs *after paying for the
call*. The right fix for the long-answer calls is not a bigger number, it is
**no number**.

## Two different things are conflated in one parameter

| | Meaning | Example | Failure mode |
| --- | --- | --- | --- |
| **Budget** | "I only want a short answer" | `complexity.py` 200 for one digit | truncation when applied to a long-answer task |
| **Ceiling** | "don't exceed the model's max" | `SAFETY_CAP`, `MODEL_MAX_OUTPUT`, 400 self-heal | HTTP 400 → the call produces nothing |

Omitting the key for long-answer calls removes both. Explicit budgets remain
valid for short answers. The registry should describe ceilings and capabilities,
not replace deliberate budgets.

## The registry solves a different (real) problem: drift

Model facts are scattered across five places and already disagree:

| Where | What it holds | Drift observed |
| --- | --- | --- |
| `swarm_config.json` | 16 aliases, team models, `model_costs`, `providers` | aliases point at `deepseek-v4-pro:cloud` / `deepseek-v4.1-flash:cloud` |
| `swarm/llm.py` | `SAFETY_CAP`, `MODEL_MAX_OUTPUT` | docstring says 32768, code says 131072 |
| `docs/MODELS.md` | human-facing alias table | still lists `deepseek-v4-flash:cloud`, `nemotron-3-nano:30b-cloud` |
| `swarm/skills/*/team.json` | per-skill model tags | `code-review-swarm` still names retired tags |
| `tests/test_llm.py` | asserted cap | stale 32768 → the failing test |

A declarative file with a **schema** (allowed keys, types, required fields)
would make a new model entry fail fast at load instead of drifting silently.

## Options

| Option | Change | Cost | Solves |
| --- | --- | --- | --- |
| **A — omit, no registry** | delete the key from both payloads when `max_tokens is None`; stop passing small numbers to long-answer callers | ~2 lines + 5 caller edits, no new file | truncation + 400, today |
| **B — declarative TOML registry** | `swarm/models.toml` holding ceiling/context/cost/capabilities per tag, loaded with `tomllib`, validated against a schema; unknown tag → omit | new file + loader + validation + package-data entry | A **plus** the drift above |
| **C — runtime discovery** | on an unknown tag, query `ollama list` / `/v1/models` / `/api/show` for its ceiling and cache it | network round trip per new model, more machinery | self-maintaining, but still needs a cache and a schema for the learned fields |

**Recommendation: A as the primitive, B as optional composition.** Make "omit"
the default so an unknown model needs **no entry at all** — omission is the safe
fallback, not a guess. The registry then becomes opt-in metadata consulted only
when a row exists. That keeps the call path independent of the metadata layer,
so the registry can grow (or be replaced) without touching `call_llm`.

## Decided design

```text
call_llm(model, messages, max_tokens=None, ...)
        |
        v
  max_tokens is None?
     yes -> registry row for this tag?
              no  -> OMIT the key entirely            (unknown model, safe)
              yes -> row.requires_max_tokens?
                       false -> OMIT the key
                       true  -> send row.max_output  (Anthropic native, etc.)
     no  -> explicit BUDGET -> clamp to row.max_output if known, then send
```

The rule is one-way: **a budget never becomes a ceiling, and a ceiling is never
invented for an unknown model.** `complexity.py`'s 200 stays a budget.

### Proposed schema (to be validated at load)

```toml
# swarm/models.toml — declarative, read-only at runtime.
# An unlisted tag is not an error: it omits max_tokens.

[defaults]
omit_max_tokens = true

[models."deepseek-v4.1-flash:cloud"]
provider = "ollama"
context_length = 1048576
requires_max_tokens = false   # set true for providers that demand the key
max_output = null             # null = unknown/unbounded; clamps EXPLICIT budgets only
input_per_1k = 0.0
output_per_1k = 0.0
capabilities = ["tools", "streaming"]

[models."deepseek-v4-pro:cloud"]
provider = "ollama"
max_output = 65536           # a known hard ceiling, folded in from MODEL_MAX_OUTPUT
```

Validation contract — enforced by the loader, so a typo fails at startup:

| Field | Type | Required | Default |
| --- | --- | --- | --- |
| `defaults.omit_max_tokens` | bool | yes | — |
| `models.<tag>.provider` | string | yes | — |
| `context_length` | int > 0 | no | `null` |
| `requires_max_tokens` | bool | no | `false` |
| `max_output` | int > 0 or `null` | no | `null` |
| `input_per_1k` / `output_per_1k` | float >= 0 | no | `0.0` |
| `capabilities` | list of strings | no | `[]` |

`FAIL ON`: unknown keys, wrong types, empty tag, negative numbers, a duplicate
tag, or a `requires_max_tokens = true` row with no `max_output`.

### Adding a model

One file, one row — no Python and no `swarm_config.json` alias required:

```toml
[models."gpt-4o-mini"]
provider = "openai"          # who serves it; this is what drives routing
max_output = 16384           # optional; omit when unknown or unbounded
context_length = 128000      # optional
input_per_1k = 0.15          # optional; 0 keeps estimated_cost_usd at 0
output_per_1k = 0.60
capabilities = ["tools", "streaming"]
```

What that row buys, all verified:

| Capability | How it works |
| --- | --- |
| **Routable by its bare tag** | `providers._split_tag` takes `provider` from this row, so `--model gpt-4o-mini` reaches the right endpoint without a `provider/` prefix |
| **Visible to the swarm** | `model_registry.known_models()` / `is_known()` / `provider_for()` |
| **Budget clamped to its ceiling** | `clamp_max_tokens` reads `max_output` from this row |
| **No JSON edit needed** | the tag is not required in `swarm_config.json` `models`; aliases stay optional sugar for the team |

One prerequisite: routing needs a `providers.<provider>` block in
`swarm_config.json` for the base URL and API-key env var — the row names the
provider, it does not carry credentials. An explicit `provider/name` prefix in a
tag always wins over the row, so `ollama/gpt-4o-mini` still goes to Ollama.

A tag with **no** row is still legal: it resolves to `ollama` and omits
`max_tokens`, exactly as before.

### What happened to the old machinery

All of it is **gone**, not merely deprecated — the ceiling now has exactly one
owner, so a stale copy cannot drift back.

| Before | Now |
| --- | --- |
| `SAFETY_CAP` / `DEFAULT_MAX_OUTPUT` constants | **deleted**; omission is the default |
| `MODEL_MAX_OUTPUT` dict in `llm.py` | **deleted**; the rows live in `models.toml` with identical values (verified row-for-row before deleting) |
| `_learned_ceiling()` / `_record_ceiling()` | **deleted**; they existed to cache a ceiling parsed out of a 400 |
| 400 self-heal that clamped to the discovered ceiling | **rewritten**: on a 400 mentioning `max_tokens`, the key is dropped and the call retried once. Recovery now uses omission rather than remembering a magic number |
| `clamp_max_tokens()` | survives, and reads **only** `models.toml`; applies **only** to an explicit budget |
| stale docstring (32768) + `test_llm.py:174` | still pending in #17 (test surface locked) |

`rg -n 'MODEL_MAX_OUTPUT|SAFETY_CAP|DEFAULT_MAX_OUTPUT|_learned_ceiling|_record_ceiling' swarm/`
now returns nothing.

Verified after removal: an unknown tag with no budget still omits the key; an
explicit budget on `deepseek-v4-pro` still clamps `999999 -> 65536` through the
TOML row; a simulated 400 mentioning `max_tokens` makes exactly two attempts
(first carrying the budget, second with the key absent) and succeeds; a 400
mentioning something else retries **zero** extra times.

## TOML, not YAML

- `tomllib` is **stdlib from Python 3.11**; `pyproject.toml` requires
  `>=3.11`. Zero new dependencies, preserving the "core is stdlib-only" rule.
- YAML would need `pyyaml` (new runtime dep). The repo has a hand-rolled YAML
  parser in `swarm/skills/_base.py`, but that is frontmatter-grade, too weak for
  a typed model schema.
- A TOML config migration for `swarm_config.json` was designed in this repo but
  never done — this is a chance to do it deliberately rather than by accident.

## Gotchas for whoever implements it

1. `[tool.setuptools.package-data]` in `pyproject.toml` currently lists only
   `prompts/*.md`, `skills/*/SKILL.md`, `skills/*/team.json`. `models.toml`
   **still needs adding** — this step was blocked by the write surface, not by
   design. Until it is added, an installed wheel has no registry, and
   `load_registry()` deliberately degrades: it prints an INFO line, returns the
   empty registry. There is **no longer an in-code fallback table** —
   `MODEL_MAX_OUTPUT` was deleted — so a wheel without the TOML simply treats
   every model as unlisted. Verified by simulating a missing file: no crash,
   and every call omits `max_tokens`. The real fix is still adding the
   package-data line.
2. `tomllib` is **read-only**, and there is no longer anywhere to write a
   learned ceiling: `_record_ceiling` was removed with the table it mutated. A
   ceiling is recorded only by measuring it and editing `models.toml`.
3. Both transports must change: `_call_native` **and** `_call_via_litellm`.
   LiteLLM's behavior with `max_tokens` omitted is unverified here.
4. Some providers (notably Anthropic's native Messages API) **require**
   `max_tokens`. The registry needs a `requires_max_tokens` flag per
   provider/model so those rows still send an explicit value.
5. `complexity.py`'s `200` is a legitimate budget — keep it. Only long-answer
   call sites should stop passing a number.
6. Streaming uses the same payload, so no separate path.
7. ~~Verify the server's default ceiling~~ **DONE**: 6115 tokens, natural stop.
   `/api/show` exposes no `num_predict` for cloud models, so this was measured
   empirically. It is not proven unlimited, only far above any budget in use.

## Open decision

- **Registry scope (#14):** NARROW — only ceiling / context / cost / capability
  flags, leaving aliases, team and providers in `swarm_config.json`; or BROAD —
  also absorb aliases, providers, team and `vision_model`, i.e. the full TOML
  migration designed in this repo but never done (touches `config.py`'s two
  loaders and every doc). Recommendation: narrow first; the broad migration is a
  separate, larger change with its own drift risk.

## Sources

- `swarm/llm.py`, `swarm/config.py`, `swarm_config.json`, `docs/MODELS.md`,
  `docs/CONFIGURATION.md`, `pyproject.toml` (read 2026-11-30)
- Live `/v1/chat/completions` probe on Ollama 0.40.17, 2026-11-30
- `https://docs.ollama.com/api/chat.md` — `num_predict` is "maximum number of
  tokens to generate"; the docs do not state its default, hence the probe
