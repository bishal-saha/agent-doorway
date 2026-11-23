import httpx2
import pytest
from pydantic import SecretStr

from agent_doorway.config import Settings
from agent_doorway.providers.router import UnknownModel, build_router


def settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg, arg-type]


def test_build_router_mock_only_by_default() -> None:
    router = build_router(settings(), httpx2.AsyncClient())
    assert router.resolve("mock")[0].provider.name == "mock"
    for model in ("claude-sonnet-5-5", "gpt-5"):
        with pytest.raises(UnknownModel):
            router.resolve(model)


def test_mock_can_be_disabled() -> None:
    router = build_router(settings(mock_provider_enabled=False), httpx2.AsyncClient())
    with pytest.raises(UnknownModel):
        router.resolve("mock")


def test_build_router_adds_anthropic_with_key() -> None:
    router = build_router(settings(anthropic_api_key=SecretStr("sk-ant-x")), httpx2.AsyncClient())
    assert router.resolve("claude-sonnet-5-5")[0].provider.name == "anthropic"


def test_build_router_adds_openai_with_base_url() -> None:
    s = settings(openai_base_url="http://localhost:11434/v1")
    assert build_router(s, httpx2.AsyncClient()).resolve("llama3.3")[0].provider.name == "openai"


def test_openai_key_alone_uses_openai_api() -> None:
    s = settings(openai_api_key=SecretStr("sk-x"))
    assert build_router(s, httpx2.AsyncClient()).resolve("gpt-5")[0].provider.name == "openai"


def test_model_routes_reach_router() -> None:
    router = build_router(settings(model_routes={"fast": ["mock-fast"]}), httpx2.AsyncClient())
    [target] = router.resolve("fast")
    assert target.model == "mock-fast"
