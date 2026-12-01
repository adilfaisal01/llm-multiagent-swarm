"""Fixed work menu + System One preflight router.

The coffee-shop model: a small fixed menu of *recipes*, each pinning what a
task of that kind always needs (skill, tools, mode, research mode, an ordered
angle pool) while leaving the *batch size* to the query. One
``/v1/systemone`` call to Clef answers four typed questions against the goal:

    work_type    choice  -> which recipe        (the task type)
    difficulty   score   -> how many workers    (N, clamped to the recipe)
    sequence     noul    -> is the work chained (may upgrade mode to pipeline)
    answer_type  choice  -> what shape the answer takes (worker prompt hint)

Nothing here writes git, commits, or pushes: recipes only *declare* an
``artifact`` and a ``synthesis_shape``, which the renderers (step 10) honor.

Design invariants (asserted by ``validate_menu``):
    * difficulty never changes the skill, tools, or research mode — a wrong
      difficulty costs worker count, never toolset;
    * N is always inside the recipe's ``n_min``/``n_max``;
    * ``mode`` is one-way: ``parallel`` may upgrade to ``pipeline`` when the
      work is chained, never the reverse (a pipeline recipe downgraded to
      parallel loses its chain and fabricates numbers).

Usage:
    from swarm.router import route

    plan = route("Impact of quantum computing on cryptography", config=cfg)
    plan.recipe.name, plan.num_workers, plan.mode
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .systemone import (
    SystemOneError,
    choice_question,
    noul_question,
    score_level,
    score_question,
    systemone_decide,
)

# Above this the work is considered chained and a parallel recipe is upgraded
# to pipeline. 0.667 is the user's chosen cut: the noul answers observed on
# clear chains sit at 0.92–0.98 and clear non-chains at 0.02–0.20, so the
# threshold only has to avoid the middle.
SEQUENCE_THRESHOLD = 0.667

# The 1–5 difficulty rubric, verbatim from swarm/complexity.py, as an ordered
# score scale (index 0 = easiest).
DIFFICULTY_CRITERIA = [
    "Simple fact lookup (e.g. 'What is the capital of France?')",
    "Straightforward explanation (e.g. 'Explain REST vs GraphQL')",
    "Multi-faceted topic needing 2-3 angles "
    "(e.g. 'Impact of quantum computing on cryptography')",
    "Complex topic needing 4+ angles with controversy or depth "
    "(e.g. 'Is the industrial revolution a disaster for humanity?')",
    "Deep philosophical/scientific question needing 5 angles "
    "(e.g. 'Philosophical implications of AI consciousness')",
]

ANSWER_TYPES = {
    "number": "A number or quantity (how many, how much, a count, a total).",
    "name": "A name — a person, place, product, or organisation.",
    "date": "A date, year, or point in time.",
    "phrase": "A short phrase, definition, or one-line answer.",
    "other": "Prose, analysis, a list, a review, or an open-ended discussion.",
}


@dataclass(frozen=True)
class Recipe:
    """One item on the fixed menu.

    Attributes:
        name: Menu key, also the ``work_type`` choice option.
        description: Shown to Clef as that option's criterion.
        skill: Skill pack that supplies tools and behaviour rules.
        mode: ``parallel`` or ``pipeline`` as the task demands by nature.
        research_mode: ``objective`` or ``subjective``.
        n_min/n_max: Bounds the difficulty level is clamped into.
        angles: Ordered pool of five worker angles; a batch of N dispatches
            the FIRST N, so the most important angles survive a small batch.
        artifact: Default renderer hint (``research_md`` | ``analysis_md`` |
            ``review_findings``). Only a hint — ``--format`` can override.
        synthesis_shape: ``cited_answer`` | ``prioritized_review`` | ``none``.
        credibility: Whether source scoring, the AI judge, ``[N]`` citations
            and a ``## Sources`` section apply.
    """

    name: str
    description: str
    skill: str
    mode: str
    research_mode: str
    n_min: int
    n_max: int
    angles: tuple[str, ...]
    artifact: str = "research_md"
    synthesis_shape: str = "cited_answer"
    credibility: bool = True

    def tool_names(self) -> tuple[str, ...]:
        """Tool names granted by this recipe's skill (derived, never stale)."""
        try:
            from .skills import get_skill_registry

            return tuple(t.name for t in get_skill_registry().tools_for(self.skill))
        except Exception:  # noqa: BLE001 - registry unavailable is not fatal
            return ()

    def batch(self, difficulty_level: int) -> int:
        """Clamp a 1–5 difficulty level into this recipe's worker bounds."""
        try:
            level = int(difficulty_level)
        except (TypeError, ValueError):
            level = self.n_min
        return max(self.n_min, min(self.n_max, level))


# ─── The menu ───
# Seven items, deliberately few: a small menu is the point. Ranges are the
# proposed defaults (quick 1-2, most 2-5, debate 3-5, catch-all 1-5).

WORK_MENU: dict[str, Recipe] = {
    "quick_lookup": Recipe(
        name="quick_lookup",
        description="One specific fact, name, date, or number that a single "
                    "authoritative lookup answers.",
        skill="search",
        mode="parallel",
        research_mode="objective",
        n_min=1,
        n_max=2,
        angles=(
            "exact fact — the specific number, name, or date asked for",
            "authoritative primary source — the official figure or record",
            "contradictions — any source that reports a different figure",
            "recency — the most recent confirmed value",
            "definition scope — what exactly the fact refers to",
        ),
    ),
    "standard_research": Recipe(
        name="standard_research",
        description="A topic needing several angles, synthesis, and cited "
                    "sources — explained rather than answered in a word.",
        skill="research",
        mode="parallel",
        research_mode="objective",
        n_min=2,
        n_max=5,
        angles=(
            "core mechanism — how it actually works",
            "current state — the latest figures, releases, and status",
            "evidence and studies — measured results, not claims",
            "trade-offs and limits — what it costs, where it fails",
            "expert disagreement — where credible sources diverge",
        ),
    ),
    "fact_check": Recipe(
        name="fact_check",
        description="Verify or debunk a specific claim; needs independent "
                    "corroboration rather than explanation.",
        skill="fact-check",
        mode="parallel",
        research_mode="objective",
        n_min=2,
        n_max=5,
        angles=(
            "the claim as stated — what exactly is being asserted",
            "primary evidence for — the strongest supporting source",
            "primary evidence against — the strongest contradicting source",
            "provenance — who originated the claim and why",
            "current status — already debunked, or still contested",
        ),
    ),
    "code_review": Recipe(
        name="code_review",
        description="Review or critique code for bugs, security, style and "
                    "performance; findings by lens.",
        skill="code-review-swarm",
        mode="parallel",
        research_mode="objective",
        n_min=2,
        n_max=5,
        angles=(
            "correctness — bugs, edge cases, wrong behaviour",
            "security — injection, unsafe calls, secrets, input validation",
            "performance — wasted work, complexity, hot spots",
            "readability and style — naming, structure, idioms",
            "testability — missing tests, how to cover it",
        ),
        artifact="review_findings",
        synthesis_shape="prioritized_review",
        credibility=False,
    ),
    "data_pipeline": Recipe(
        name="data_pipeline",
        description="Read files or data, compute, and report numbers; the "
                    "steps depend on each other.",
        skill="data-analysis",
        mode="pipeline",
        research_mode="objective",
        n_min=2,
        n_max=5,
        angles=(
            "inspect the data — shape, columns, units, missing values",
            "extract and clean — the rows and fields that matter",
            "compute — the actual arithmetic, in code not in the head",
            "validate — cross-check totals and sanity-check magnitudes",
            "report — the answer plus the assumptions behind it",
        ),
        artifact="analysis_md",
    ),
    "debate": Recipe(
        name="debate",
        description="Compare opposing viewpoints on a contested question; "
                    "multiple perspectives, not a single verdict.",
        skill="debate",
        mode="parallel",
        research_mode="subjective",
        n_min=3,
        n_max=5,
        angles=(
            "the strongest case for",
            "the strongest case against",
            "the empirical evidence on both sides",
            "the underlying values or assumptions in conflict",
            "where the mainstream position currently lands",
        ),
    ),
    "house_blend": Recipe(
        name="house_blend",
        description="None of the above, or the task type is genuinely "
                    "unclear — a general-purpose mix.",
        skill="default",
        mode="parallel",
        research_mode="objective",
        n_min=1,
        n_max=5,
        angles=(
            "core question — answer it directly",
            "background — what context the answer depends on",
            "evidence — sources that can be checked",
            "counterpoint — what would make this answer wrong",
            "synthesis — the takeaway for the reader",
        ),
    ),
}

DEFAULT_RECIPE = "house_blend"


@dataclass(frozen=True)
class WorkPlan:
    """The single source of truth for one run.

    Derived artifacts — per-worker prompts, the ``preflight_done`` payload, the
    synthesis briefing, the renderer choice — all read from here.
    """

    goal: str
    recipe: Recipe
    num_workers: int
    mode: str
    depends_on: tuple
    answer_type: str
    sequence: float
    source: str = "clef"
    model: str = ""
    difficulty_score: float = 0.0
    difficulty_confidence: float = 0.0
    work_type_probabilities: dict = field(default_factory=dict)
    work_type_confidence: float = 0.0
    answer_type_confidence: float = 0.0

    @property
    def skill(self) -> str:
        return self.recipe.skill

    @property
    def research_mode(self) -> str:
        return self.recipe.research_mode

    @property
    def artifact(self) -> str:
        return self.recipe.artifact

    @property
    def synthesis_shape(self) -> str:
        return self.recipe.synthesis_shape

    @property
    def credibility(self) -> bool:
        return self.recipe.credibility

    @property
    def difficulty_level(self) -> int:
        """The 1–5 level the batch size was derived from."""
        return score_level({"score": self.difficulty_score},
                           levels=len(DIFFICULTY_CRITERIA)) + 1

    def dispatched_angles(self) -> tuple[str, ...]:
        """The first N angles — what this batch will actually work on."""
        return self.recipe.angles[: self.num_workers]

    def to_dict(self) -> dict:
        """JSON-serializable view for ``result["work_plan"]`` and the TUI."""
        return {
            "goal": self.goal,
            "recipe": self.recipe.name,
            "recipe_description": self.recipe.description,
            "skill": self.recipe.skill,
            "tools": list(self.recipe.tool_names()),
            "num_workers": self.num_workers,
            "mode": self.mode,
            "depends_on": list(self.depends_on),
            "answer_type": self.answer_type,
            "sequence": round(self.sequence, 4),
            "difficulty_score": round(self.difficulty_score, 4),
            "difficulty_level": self.difficulty_level,
            "difficulty_confidence": round(self.difficulty_confidence, 4),
            "work_type_confidence": round(self.work_type_confidence, 4),
            "work_type_probabilities": {
                k: round(v, 4) for k, v in self.work_type_probabilities.items()
            },
            "answer_type_confidence": round(self.answer_type_confidence, 4),
            "angles": list(self.recipe.angles),
            "dispatched_angles": list(self.dispatched_angles()),
            "n_min": self.recipe.n_min,
            "n_max": self.recipe.n_max,
            "research_mode": self.recipe.research_mode,
            "artifact": self.recipe.artifact,
            "synthesis_shape": self.recipe.synthesis_shape,
            "credibility": self.recipe.credibility,
            "source": self.source,
            "model": self.model,
        }


# ─── Questions ───


def build_questions(menu: dict[str, Recipe] | None = None) -> dict:
    """Build the four typed questions sent to Clef in one call."""
    menu = menu or WORK_MENU
    return {
        "work_type": choice_question(
            "Which kind of work does this request ask for? Pick exactly one "
            "category from the menu.",
            {name: r.description for name, r in menu.items()},
        ),
        "difficulty": score_question(
            "How demanding is this request? Score it on the scale from the "
            "least to the most demanding.",
            DIFFICULTY_CRITERIA,
        ),
        "sequence": noul_question(
            "Do the steps of this request depend on each other, so that one "
            "step must finish before another can start? Answer true when later "
            "work needs earlier results; false when the steps are independent "
            "and can run at the same time.",
            {"true": "Steps are chained; later work needs earlier results.",
             "false": "Steps are independent and can run at once."},
        ),
        "answer_type": choice_question(
            "What shape should the final answer take?",
            ANSWER_TYPES,
        ),
    }


# ─── The router ───


def _as_float(value, default: float = 0.0) -> float:
    """Best-effort float from model output. Never raises.

    The System One response is untrusted input: a field can arrive as a string,
    ``null``, or missing entirely. A bare ``float(...)`` would abort the whole
    run over one odd field.
    """
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def route(
    goal: str,
    *,
    config: dict | None = None,
    model: str | None = None,
    state=None,
    menu: dict[str, Recipe] | None = None,
    cost=None,
    model_rates: dict | None = None,
    retry_cfg: dict | None = None,
    timeout: int = 120,
) -> WorkPlan:
    """Decide the WorkPlan for a goal with one System One call.

    Args:
        goal: The user's request (used as the decision state).
        config: Loaded swarm config dict.
        model: System One model tag; falls back to config ``router_model``,
            then ``clef:27b-cloud``.
        state: Optional override for the decision state (e.g. an object
            carrying the goal plus file contents).
        menu: Optional alternative menu (defaults to ``WORK_MENU``).
        cost: Optional ``RunCost`` accumulator.
        model_rates: Optional ``{input_per_1k, output_per_1k}``.
        retry_cfg: Optional retry policy.
        timeout: Per-attempt timeout.

    Returns:
        A ``WorkPlan``. On a hard System One failure the plan falls back to
        ``house_blend`` at N=3 with ``source="fallback"`` — a static default,
        not an LLM escape hatch.

    Raises:
        ValueError: The model answered a recipe name that is not on the menu.
    """
    menu = menu or WORK_MENU
    chosen_model = model or (config or {}).get("router_model") or "clef:27b-cloud"

    try:
        answers, _usage = systemone_decide(
            state if state is not None else goal,
            build_questions(menu),
            model=chosen_model,
            config=config,
            timeout=timeout,
            retry_cfg=retry_cfg,
            cost=cost,
            model_rates=model_rates,
        )
    except SystemOneError:
        fallback = menu[DEFAULT_RECIPE]
        return _assemble(
            goal, fallback, difficulty_level=3, sequence=0.0,
            answer_type="other", source="fallback", model=chosen_model,
        )

    work_type = answers.get("work_type") or {}
    recipe_name = work_type.get("choice")
    if recipe_name not in menu:
        raise ValueError(
            f"router picked unknown recipe {recipe_name!r}; "
            f"menu is {sorted(menu)}"
        )
    recipe = menu[recipe_name]

    difficulty = answers.get("difficulty") or {}
    level = score_level(difficulty, levels=len(DIFFICULTY_CRITERIA)) + 1

    sequence_answer = answers.get("sequence") or {}
    try:
        sequence = float(sequence_answer.get("noul", 0.0))
    except (TypeError, ValueError):
        sequence = 0.0

    answer_type = (answers.get("answer_type") or {}).get("choice")
    if answer_type not in ANSWER_TYPES:
        answer_type = "other"

    plan = _assemble(
        goal, recipe, difficulty_level=level, sequence=sequence,
        answer_type=answer_type, source="clef", model=chosen_model,
    )
    # Carry the distribution detail across (frozen dataclass -> rebuild).
    from dataclasses import replace

    probs = work_type.get("probabilities")
    return replace(
        plan,
        difficulty_score=_as_float(difficulty.get("score")),
        difficulty_confidence=_as_float(difficulty.get("confidence")),
        work_type_probabilities={
            k: _as_float(v) for k, v in probs.items()
        } if isinstance(probs, dict) else {},
        work_type_confidence=_as_float(work_type.get("confidence")),
        answer_type_confidence=_as_float(
            (answers.get("answer_type") or {}).get("confidence")
        ),
    )


def _assemble(goal: str, recipe: Recipe, *, difficulty_level: int,
              sequence: float, answer_type: str, source: str,
              model: str) -> WorkPlan:
    """Turn a recipe + difficulty into a WorkPlan, applying the mode rule."""
    num_workers = recipe.batch(difficulty_level)

    # One-way upgrade: chained work turns a parallel recipe into a pipeline.
    # Never the reverse — a pipeline recipe downgraded to parallel loses its
    # chain and downstream workers would compute on data they never received.
    mode = recipe.mode
    if mode == "parallel" and sequence > SEQUENCE_THRESHOLD:
        mode = "pipeline"

    if mode == "pipeline":
        # The runner stores ONE parent per worker, so the only faithful shape
        # for "later work needs earlier results" is a strict linear chain.
        depends_on = tuple(None if i == 0 else i - 1 for i in range(num_workers))
    else:
        depends_on = tuple(None for _ in range(num_workers))

    return WorkPlan(
        goal=goal,
        recipe=recipe,
        num_workers=num_workers,
        mode=mode,
        depends_on=depends_on,
        answer_type=answer_type,
        sequence=sequence,
        # ``difficulty_level`` is derived from this score, so record it here or
        # the property would disagree with the level the batch was sized from
        # (the fallback plan would claim level 1 while running 3 workers).
        # ``route()`` overlays the model's real score over this afterwards.
        difficulty_score=float(difficulty_level - 1),
        source=source,
        model=model,
    )


def validate_menu(menu: dict[str, Recipe] | None = None) -> list[str]:
    """Check the menu against the design invariants.

    Returns:
        A list of problems; empty means the menu is valid.
    """
    menu = menu or WORK_MENU
    problems: list[str] = []
    try:
        from .skills import get_skill_registry

        registry = get_skill_registry()
        known_skills = set(registry.names())
    except Exception:  # noqa: BLE001 - registry unavailable
        known_skills = set()

    valid_artifacts = {"research_md", "analysis_md", "review_findings"}
    valid_shapes = {"cited_answer", "prioritized_review", "none"}

    for name, r in menu.items():
        if r.name != name:
            problems.append(f"{name}: recipe.name {r.name!r} does not match key")
        if known_skills and r.skill not in known_skills:
            problems.append(f"{name}: unknown skill {r.skill!r}")
        if r.mode not in ("parallel", "pipeline"):
            problems.append(f"{name}: bad mode {r.mode!r}")
        if not (1 <= r.n_min <= r.n_max <= 5):
            problems.append(
                f"{name}: bad range n_min={r.n_min} n_max={r.n_max}"
            )
        if len(r.angles) != 5:
            problems.append(f"{name}: expected 5 angles, got {len(r.angles)}")
        if len(set(r.angles)) != len(r.angles):
            problems.append(f"{name}: duplicate angles")
        if r.artifact not in valid_artifacts:
            problems.append(f"{name}: bad artifact {r.artifact!r}")
        if r.synthesis_shape not in valid_shapes:
            problems.append(f"{name}: bad synthesis_shape {r.synthesis_shape!r}")
        if r.synthesis_shape == "prioritized_review" and r.credibility:
            problems.append(
                f"{name}: a prioritized_review recipe must not score sources"
            )
    if DEFAULT_RECIPE not in menu:
        problems.append(f"default recipe {DEFAULT_RECIPE!r} missing from menu")
    return problems
