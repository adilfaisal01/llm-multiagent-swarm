"""Renderer registry — maps a recipe's artifact hint to a file writer.

The result dict is the canonical output; ``plan.artifact`` is only a *default*
hint, which a caller may override (``--format``). Entries map an artifact hint
to the NAME of a writer in ``swarm.output``; the caller resolves that name to a
function at call time, which keeps the writer patchable and keeps the mapping
free of import cycles.
"""

from __future__ import annotations

ARTIFACT_RENDERERS: dict[str, str] = {
    # artifact hint -> renderer function name in swarm.output
    "research_md": "save_markdown",
    "analysis_md": "save_report",
    "review_findings": "save_review",
}

DEFAULT_ARTIFACT = "research_md"


def renderer_name(artifact: str | None) -> str | None:
    """Return the renderer function name for an artifact hint, else ``None``.

    A missing hint falls back to ``research_md``. An *unknown* hint returns
    ``None`` on purpose, so the caller can warn instead of silently writing the
    wrong shape of file.
    """
    return ARTIFACT_RENDERERS.get(artifact or DEFAULT_ARTIFACT)


def supported() -> list[str]:
    """Artifact hints this build can render, sorted for a CLI message."""
    return sorted(ARTIFACT_RENDERERS)
