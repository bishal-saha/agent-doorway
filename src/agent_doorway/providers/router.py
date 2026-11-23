"""Pick the provider for a model name, and build the set of providers from the settings.

Phase 2 routes by prefix. Phase 3 replaces this with model aliases and fallback chains.
"""

from collections.abc import Mapping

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


class ProviderRouter:
    def __init__(self, providers: Mapping[str, Provider]) -> None:
        self._providers = dict(providers)

    def resolve(self, model: str) -> Provider:
        if model == "mock" or model.startswith("mock-"):
            name = "mock"
        elif model.startswith("claude-"):
            name = "anthropic"
        else:
            name = "openai"  # any OpenAI-compatible server: OpenAI itself, vLLM, Ollama, ...
        provider = self._providers.get(name)
        if provider is None:
            raise UnknownModel(model)
        return provider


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
    return ProviderRouter(providers)
