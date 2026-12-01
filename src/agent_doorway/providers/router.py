"""Turn a model name into an ordered list of (provider, model) targets, and build the providers.

A plain model name is routed by prefix to one provider. An **alias** (e.g. ``smart``) expands to
its fallback chain from the settings, e.g. ``["claude-sonnet-5-5", "gpt-5", "mock"]``: the
dispatcher tries them in order.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import httpx2

from agent_doorway.config import Settings
from agent_doorway.providers.anthropic import AnthropicProvider
from agent_doorway.providers.base import Provider
from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.openai_compat import OpenAICompatProvider


class UnknownModel(Exception):
    def __init__(self, model: str) -> None:
        super().__init__(f"model {model!r} is not available")
        self.model = model


@dataclass(frozen=True)
class Target:
    provider: Provider
    model: str  # the upstream model name to send, e.g. "claude-sonnet-5-5"


class ProviderRouter:
    def __init__(
        self, providers: Mapping[str, Provider], routes: Mapping[str, Sequence[str]] | None = None
    ) -> None:
        self._providers = dict(providers)
        self._routes = {alias: list(chain) for alias, chain in (routes or {}).items()}

    def _provider_for(self, model: str) -> Provider | None:
        if model == "mock" or model.startswith("mock-"):
            name = "mock"
        elif model.startswith("claude-"):
            name = "anthropic"
        else:
            name = "openai"  # any OpenAI-compatible server: OpenAI itself, vLLM, Ollama, ...
        return self._providers.get(name)

    def aliases(self) -> frozenset[str]:
        """The configured alias names (bounded: they come from settings, not from clients)."""
        return frozenset(self._routes)

    def targets(self) -> frozenset[str]:
        """Every model name in a configured fallback chain."""
        return frozenset(name for chain in self._routes.values() for name in chain)

    def resolve(self, model: str) -> list[Target]:
        # Chain entries are real model names, never other aliases: no loops, easy to read.
        names = self._routes.get(model, [model])
        targets = [
            Target(provider, name)
            for name in names
            if (provider := self._provider_for(name)) is not None  # skip unconfigured providers
        ]
        if not targets:
            raise UnknownModel(model)
        return targets


OPENAI_API_URL = "https://api.openai.com/v1"


def build_router(settings: Settings, client: httpx2.AsyncClient) -> ProviderRouter:
    """Enable each provider that is configured. With no settings at all, only the mock runs."""
    providers: dict[str, Provider] = {}
    timeout = settings.upstream_timeout_seconds
    if settings.mock_provider_enabled:
        providers["mock"] = MockProvider()
    if settings.anthropic_api_key is not None:
        providers["anthropic"] = AnthropicProvider(
            api_key=settings.anthropic_api_key.get_secret_value(),
            base_url=settings.anthropic_base_url,
            client=client,
            timeout_seconds=timeout,
        )
    openai_key = settings.openai_api_key.get_secret_value() if settings.openai_api_key else None
    # A base URL alone means a local server (no key); a key alone means OpenAI itself.
    openai_url = settings.openai_base_url or (OPENAI_API_URL if openai_key else None)
    if openai_url is not None:
        providers["openai"] = OpenAICompatProvider(
            base_url=openai_url, api_key=openai_key, client=client, timeout_seconds=timeout
        )
    return ProviderRouter(providers, routes=settings.model_routes)
