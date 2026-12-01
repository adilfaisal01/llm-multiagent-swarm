"""Declarative model metadata loader — ``swarm/models.toml``.

The single owner of model FACT: output ceiling, context length, cost rates and
capabilities. Composition (alias → tag, team membership, provider base URLs)
stays in ``swarm_config.json``, so no fact is duplicated and nothing drifts.

Scope is deliberately narrow. Everything here answers "what can this model
do?"; nothing here answers "which model should we use?".

Two rules give this module its shape:

1. **An unlisted tag is not an error.** A model with no row omits ``max_tokens``
   and the server applies its own default. Guessing a ceiling is the dangerous
   move — a cap above the real one is a hard HTTP 400 that produces nothing.
2. **A malformed row fails at load**, not at request time. A typo in a tag or a
   negative cost is caught when the registry is read, not three calls later.

``tomllib`` is stdlib from Python 3.11 (``pyproject.toml`` requires >=3.11),
so the core stays dependency-free. It is also read-only: ceilings learned from
an HTTP 400 are cached in memory by ``swarm.llm`` and never written back.
"""

from __future__ import annotations

import os
import sys
import tomllib

#: Absolute path to the shipped registry. Resolved relative to this module so
#: it works from a source checkout and an installed wheel alike.
DEFAULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models.toml")

#: Top-level keys the file may contain.
_ALLOWED_TOP = frozenset({"defaults", "models"})

#: Keys a ``[models."<tag>"]`` row may contain, mapped to a required flag.
_ALLOWED_ROW = {
    "provider": True,
    "context_length": False,
    "requires_max_tokens": False,
    "max_output": False,
    "input_per_1k": False,
    "output_per_1k": False,
    "capabilities": False,
}

#: Row fields that must be a positive integer when present.
_POSITIVE_INT_FIELDS = ("context_length", "max_output")

#: Row fields that must be a non-negative number when present.
_COST_FIELDS = ("input_per_1k", "output_per_1k")

# Process-level cache; ``reset_registry()`` clears it.
_CACHE: dict | None = None


class ModelRegistryError(ValueError):
    """A malformed ``models.toml``. Raised at load, naming the offending field."""

    def __init__(self, field: str, message: str) -> None:
        self.field = field
        super().__init__(f"models.toml: {field}: {message}")


def _empty_registry() -> dict:
    """The registry used when no file is available (wheel missing package-data)."""
    return {"defaults": {"omit_max_tokens": True}, "models": {}}


def _require_bool(value, field: str) -> bool:
    if not isinstance(value, bool):
        raise ModelRegistryError(field, f"must be a boolean, got {type(value).__name__}")
    return value


def _validate_row(tag: str, row: object) -> dict:
    """Validate one model row, returning a normalized copy.

    Args:
        tag: The model tag (the TOML table key).
        row: Whatever TOML parsed for that tag.

    Returns:
        The row with defaults filled in.

    Raises:
        ModelRegistryError: On any schema violation.
    """
    if not tag or not isinstance(tag, str):
        raise ModelRegistryError("models", "model tags must be non-empty strings")
    if not isinstance(row, dict):
        raise ModelRegistryError(f"models.{tag}", "must be a table")

    unknown = sorted(set(row) - set(_ALLOWED_ROW))
    if unknown:
        raise ModelRegistryError(
            f"models.{tag}", f"unknown key(s) {unknown}; allowed: {sorted(_ALLOWED_ROW)}"
        )
    for key, required in _ALLOWED_ROW.items():
        if required and key not in row:
            raise ModelRegistryError(f"models.{tag}", f"missing required key {key!r}")

    provider = row["provider"]
    if not isinstance(provider, str) or not provider.strip():
        raise ModelRegistryError(f"models.{tag}.provider", "must be a non-empty string")

    for key in _POSITIVE_INT_FIELDS:
        if key in row:
            value = row[key]
            # bool is an int subclass; reject it explicitly.
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ModelRegistryError(
                    f"models.{tag}.{key}", f"must be a positive integer, got {value!r}"
                )

    costs = {"input_per_1k": 0.0, "output_per_1k": 0.0}
    for key in _COST_FIELDS:
        if key in row:
            value = row[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ModelRegistryError(
                    f"models.{tag}.{key}", f"must be a non-negative number, got {value!r}"
                )
            # Coerce from the value just validated, so no unguarded parse runs.
            costs[key] = float(value)

    requires = _require_bool(
        row.get("requires_max_tokens", False), f"models.{tag}.requires_max_tokens"
    )
    if requires and row.get("max_output") is None:
        raise ModelRegistryError(
            f"models.{tag}",
            "requires_max_tokens = true needs a max_output to send (the provider "
            "rejects a request without the key)",
        )

    caps = row.get("capabilities", [])
    if not isinstance(caps, list) or any(not isinstance(c, str) for c in caps):
        raise ModelRegistryError(
            f"models.{tag}.capabilities", "must be a list of strings"
        )

    normalized = {
        "provider": provider.strip(),
        "context_length": row.get("context_length"),
        "requires_max_tokens": requires,
        "max_output": row.get("max_output"),
        "input_per_1k": costs["input_per_1k"],
        "output_per_1k": costs["output_per_1k"],
        "capabilities": list(caps),
    }
    return normalized


def _validate(raw: object) -> dict:
    """Validate a parsed ``models.toml`` document."""
    if not isinstance(raw, dict):
        raise ModelRegistryError("<root>", "must be a TOML table")

    unknown = sorted(set(raw) - _ALLOWED_TOP)
    if unknown:
        raise ModelRegistryError(
            "<root>", f"unknown top-level key(s) {unknown}; allowed: {sorted(_ALLOWED_TOP)}"
        )

    defaults = raw.get("defaults")
    if not isinstance(defaults, dict):
        raise ModelRegistryError("defaults", "missing required [defaults] table")
    unknown_defaults = sorted(set(defaults) - {"omit_max_tokens"})
    if unknown_defaults:
        raise ModelRegistryError(
            "defaults", f"unknown key(s) {unknown_defaults}; allowed: ['omit_max_tokens']"
        )
    omit = _require_bool(
        defaults.get("omit_max_tokens"), "defaults.omit_max_tokens"
    )

    models_raw = raw.get("models", {})
    if not isinstance(models_raw, dict):
        raise ModelRegistryError("models", "must be a table of model tags")

    models = {tag: _validate_row(tag, row) for tag, row in models_raw.items()}
    return {"defaults": {"omit_max_tokens": omit}, "models": models}


def load_registry(path: str | None = None, *, force: bool = False) -> dict:
    """Load and validate the model registry, caching the result.

    A missing file is not an error: the empty registry is returned and a note
    goes to stderr. That keeps a wheel built without the package-data entry
    working (it simply behaves as if every model were unlisted) instead of
    crashing on import.

    Args:
        path: Override the registry path. Defaults to ``models.toml`` beside
            this module.
        force: Bypass and refresh the cache.

    Returns:
        ``{"defaults": {"omit_max_tokens": bool}, "models": {tag: row}}``

    Raises:
        ModelRegistryError: If the file exists but violates the schema, or is
            not valid TOML.
    """
    global _CACHE
    if _CACHE is not None and not force and path is None:
        return _CACHE

    target = path or DEFAULT_PATH
    if not os.path.exists(target):
        if path is not None:
            raise ModelRegistryError(target, "file not found")
        print(
            f"  [INFO] {target} not found; no model ceilings registered "
            "(max_tokens is omitted for every model)",
            file=sys.stderr,
        )
        registry = _empty_registry()
    else:
        try:
            with open(target, "rb") as f:
                raw = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise ModelRegistryError(target, f"invalid TOML: {e}") from e
        registry = _validate(raw)

    if path is None:
        _CACHE = registry
    return registry


def reset_registry() -> None:
    """Drop the cached registry (tests, or after editing models.toml)."""
    global _CACHE
    _CACHE = None


def model_row(tag: str) -> dict | None:
    """Return the validated row for ``tag``, or ``None`` when unlisted.

    ``None`` is a normal answer, not a failure: an unlisted model simply has
    no recorded facts, and callers omit ``max_tokens`` for it.
    """
    if not tag:
        return None
    try:
        return load_registry()["models"].get(tag)
    except ModelRegistryError:
        # A broken registry must not take down an unrelated request; the
        # loader already named the field on first load.
        return None


def max_output(tag: str) -> int | None:
    """Known output ceiling for ``tag``, or ``None`` when unknown/unbounded."""
    row = model_row(tag)
    return row["max_output"] if row else None


def requires_max_tokens(tag: str) -> bool:
    """True when the provider rejects a request that omits ``max_tokens``."""
    row = model_row(tag)
    return bool(row and row["requires_max_tokens"])


def omit_by_default() -> bool:
    """True when an unspecified budget should be omitted (the shipped default)."""
    try:
        return bool(load_registry()["defaults"]["omit_max_tokens"])
    except ModelRegistryError:
        return True


def known_models() -> dict[str, dict]:
    """Every declared model, keyed by tag — the catalog the swarm can enumerate.

    This is what makes ``models.toml`` a source of truth rather than a comment:
    a row here is a model the swarm knows about, and adding one is the whole
    recipe for making a model available.
    """
    return dict(load_registry()["models"])


def is_known(tag: str) -> bool:
    """True when ``tag`` has a declared row. Unknown tags are legal, not errors."""
    return model_row(tag) is not None


def provider_for(tag: str) -> str | None:
    """Declared provider for ``tag`` (``ollama``, ``openai``, ...), or ``None``.

    Used by ``swarm.providers`` so a bare tag routes to the right endpoint. An
    explicit ``provider/name`` prefix still wins over this.
    """
    row = model_row(tag)
    return row["provider"] if row else None


def cost_rates(tag: str) -> dict | None:
    """``{input_per_1k, output_per_1k}`` for ``tag``, or ``None`` if all zero."""
    row = model_row(tag)
    if not row:
        return None
    if not row["input_per_1k"] and not row["output_per_1k"]:
        return None
    return {
        "input_per_1k": row["input_per_1k"],
        "output_per_1k": row["output_per_1k"],
    }
