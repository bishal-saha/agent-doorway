import pytest

from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.router import ProviderRouter, UnknownModel


class Named(MockProvider):
    def __init__(self, name: str) -> None:
        self.name = name


@pytest.mark.parametrize(
    ("model", "provider"),
    [
        ("mock", "mock"),
        ("mock-fast", "mock"),
        ("claude-sonnet-5-5", "anthropic"),
        ("gpt-5", "openai"),
        ("llama3.3", "openai"),  # anything else goes to the OpenAI-compatible upstream
    ],
)
def test_router_routes_by_prefix(model: str, provider: str) -> None:
    router = ProviderRouter({n: Named(n) for n in ("mock", "anthropic", "openai")})
    assert router.resolve(model).name == provider


def test_router_unknown_when_provider_missing() -> None:
    router = ProviderRouter({"mock": MockProvider()})
    with pytest.raises(UnknownModel) as info:
        router.resolve("claude-sonnet-5-5")
    assert info.value.model == "claude-sonnet-5-5"


def test_mockish_names_do_not_route_to_mock() -> None:
    router = ProviderRouter({"mock": MockProvider()})
    with pytest.raises(UnknownModel):
        router.resolve("mockingbird")  # only "mock" or "mock-*"
