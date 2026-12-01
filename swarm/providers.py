"""Provider resolution — maps model tags to endpoints, keys, and headers.

Model tags carry a ``provider/name`` shape (e.g. ``openai/gpt-4o``,
``ollama/deepseek-v4-flash:cloud``). The provider prefix selects a block
from the config ``providers`` dict; the remainder is the model name sent
to the API.

A bare tag with no ``/`` takes its provider from its ``swarm/models.toml`` row
when one declares it, so adding a model there makes it routable without editing
``swarm_config.json``. Bare tags with no row fall back to ``ollama``, exactly as
before.

Also exposes LiteLLM detection so ``swarm/llm.py`` can dispatch to the
optional ``litellm`` transport when installed.
"""

from __future__ import annotations

import importlib.util
import os
import sys

from . import model_registry

DEFAULT_OLLAMA_BASE = "http://localhost:11434/v1"

_litellm_available: bool | None = None


def resolve_endpoint(model_tag: str, config: dict | None = None) -> tuple[str, str, dict, str | None]:
    """Resolve a model tag to (base_url, api_model, headers, api_key).

    Args:
        model_tag: ``provider/name`` or a bare tag. A bare tag uses its
            ``models.toml`` provider when declared, else ``ollama``.
        config: Loaded swarm config dict. May contain a ``providers``
            block mapping provider names to ``{base_url, api_key_env}``.

    Returns:
        ``(base_url, api_model, headers, api_key)`` where ``headers``
        includes ``Authorization: Bearer`` when an API key resolves.
    """
    provider, name = _split_tag(model_tag)
    prov_cfg = ((config or {}).get("providers") or {}).get(provider) or {}

    base_url = prov_cfg.get("base_url") or _default_base_url(provider)
    api_key = _resolve_api_key(prov_cfg.get("api_key_env"))

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    return base_url, name, headers, api_key


def has_litellm() -> bool:
    """True if the optional ``litellm`` package is available (cached).

    ``sys.modules`` is consulted first: an entry that is present and not None
    means the module is already loaded (or deliberately injected), which is the
    same answer ``import`` would give. Otherwise ``find_spec`` checks whether it
    could be loaded, so this never has to execute the optional import.
    """
    global _litellm_available
    if _litellm_available is None:
        if "litellm" in sys.modules:
            _litellm_available = sys.modules["litellm"] is not None
        else:
            try:
                _litellm_available = importlib.util.find_spec("litellm") is not None
            except (ImportError, ValueError):
                _litellm_available = False
    return _litellm_available


def should_use_litellm(config: dict | None = None, model_tag: str = "") -> bool:
    """Whether to route through LiteLLM for a call.

    Honors an explicit ``use_litellm`` bool in config; otherwise auto-
    detects (True when litellm is installed).
    """
    cfg = config or {}
    explicit = cfg.get("use_litellm")
    if explicit is not None:
        return bool(explicit)
    return has_litellm()


def _split_tag(model_tag: str) -> tuple[str, str]:
    """Split ``provider/name`` → (provider, name).

    An explicit ``provider/`` prefix always wins. A bare tag takes its provider
    from its ``models.toml`` row when one declares it — that is what makes a row
    added there usable across the swarm without touching ``swarm_config.json``.
    A bare tag with no row keeps the historical ``ollama`` fallback.
    """
    if "/" in model_tag:
        provider, name = model_tag.split("/", 1)
        return provider, name
    provider = model_registry.provider_for(model_tag) or "ollama"
    return provider, model_tag


def _default_base_url(provider: str) -> str:
    """Default base URL for a provider when config omits it."""
    if provider == "ollama":
        raw = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
        if not raw.startswith("http"):
            raw = f"http://{raw}"
        return raw.rstrip("/") + "/v1"
    return DEFAULT_OLLAMA_BASE


def _resolve_api_key(env_name: str | None) -> str | None:
    """Read an API key from the named env var, else None."""
    if not env_name:
        return None
    return os.environ.get(env_name) or None
