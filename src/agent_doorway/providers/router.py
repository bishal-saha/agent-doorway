"""Pick the provider for a model name.

Phase 2 routes by prefix. Phase 3 replaces this with model aliases and fallback chains.
"""

from collections.abc import Mapping

from agent_doorway.providers.base import Provider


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
