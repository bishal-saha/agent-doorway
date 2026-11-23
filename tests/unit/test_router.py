import pytest

from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.router import ProviderRouter, Target, UnknownModel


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
    [target] = router.resolve(model)
    assert target.provider.name == provider
    assert target.model == model


def test_router_unknown_when_provider_missing() -> None:
    router = ProviderRouter({"mock": MockProvider()})
    with pytest.raises(UnknownModel) as info:
        router.resolve("claude-sonnet-5-5")
    assert info.value.model == "claude-sonnet-5-5"


def test_mockish_names_do_not_route_to_mock() -> None:
    router = ProviderRouter({"mock": MockProvider()})
    with pytest.raises(UnknownModel):
        router.resolve("mockingbird")  # only "mock" or "mock-*"


def all_providers() -> dict[str, Named]:
    return {n: Named(n) for n in ("mock", "anthropic", "openai")}


def test_alias_expands_to_chain() -> None:
    providers = all_providers()
    router = ProviderRouter(providers, routes={"smart": ["claude-sonnet-5-5", "gpt-5", "mock"]})
    assert router.resolve("smart") == [
        Target(providers["anthropic"], "claude-sonnet-5-5"),
        Target(providers["openai"], "gpt-5"),
        Target(providers["mock"], "mock"),
    ]


def test_alias_skips_unconfigured() -> None:
    mock = MockProvider()
    router = ProviderRouter({"mock": mock}, routes={"smart": ["claude-sonnet-5-5", "mock"]})
    assert router.resolve("smart") == [Target(mock, "mock")]


def test_alias_all_unconfigured_unknown() -> None:
    router = ProviderRouter({"mock": MockProvider()}, routes={"smart": ["claude-sonnet-5-5"]})
    with pytest.raises(UnknownModel):
        router.resolve("smart")


def test_aliases_do_not_nest() -> None:
    # A chain entry is always a real model name, never another alias.
    router = ProviderRouter(all_providers(), routes={"a": ["b"], "b": ["mock"]})
    [target] = router.resolve("a")
    assert target.model == "b"
    assert target.provider.name == "openai"
