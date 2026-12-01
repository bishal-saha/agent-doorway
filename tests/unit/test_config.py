import pytest
from pydantic import SecretStr, ValidationError

from agent_doorway.config import Settings


def make_settings() -> Settings:
    # _env_file=None: a developer's local .env must never leak into tests.
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_defaults() -> None:
    s = make_settings()
    assert s.env == "dev"
    assert s.database_url == "postgresql+asyncpg://doorway:doorway@localhost:5432/doorway"
    assert s.redis_url == "redis://localhost:6379/0"
    assert s.log_level == "INFO"
    assert s.probe_timeout_seconds == 2.0


def test_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOORWAY_ENV", "prod")
    monkeypatch.setenv("DOORWAY_REDIS_URL", "redis://cache:6379/1")
    s = make_settings()
    assert s.env == "prod"
    assert s.redis_url == "redis://cache:6379/1"


def test_invalid_env_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOORWAY_ENV", "staging")
    with pytest.raises(ValidationError):
        make_settings()


def test_bad_database_scheme_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOORWAY_DATABASE_URL", "mysql://u:p@db/x")
    with pytest.raises(ValidationError):
        make_settings()


def test_bad_redis_scheme_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOORWAY_REDIS_URL", "http://cache:6379")
    with pytest.raises(ValidationError):
        make_settings()


@pytest.mark.parametrize("value", ["0", "-1", "31"])
def test_probe_timeout_bounds(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("DOORWAY_PROBE_TIMEOUT_SECONDS", value)
    with pytest.raises(ValidationError):
        make_settings()


def test_bad_dsn_error_hides_password(monkeypatch: pytest.MonkeyPatch) -> None:
    # The most likely mistake (forgetting +asyncpg) must not print the password at startup.
    monkeypatch.setenv("DOORWAY_DATABASE_URL", "postgresql://admin:Sup3rS3cret@prod-db/app")
    with pytest.raises(ValidationError) as excinfo:
        make_settings()
    assert "Sup3rS3cret" not in str(excinfo.value)


def test_provider_defaults() -> None:
    s = make_settings()
    assert s.anthropic_api_key is None
    assert s.anthropic_base_url == "https://api.anthropic.com"
    assert s.openai_api_key is None
    assert s.openai_base_url is None
    assert s.mock_provider_enabled is True
    assert s.upstream_timeout_seconds == 60


def test_settings_reads_plain_anthropic_key(monkeypatch: pytest.MonkeyPatch) -> None:
    # The usual name works, so an existing ANTHROPIC_API_KEY needs no renaming.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-plain")
    assert make_settings().anthropic_api_key == SecretStr("sk-ant-test-plain")


def test_doorway_prefixed_key_also_works(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOORWAY_OPENAI_API_KEY", "sk-test-prefixed")
    monkeypatch.setenv("DOORWAY_OPENAI_BASE_URL", "http://localhost:11434/v1")
    s = make_settings()
    assert s.openai_api_key == SecretStr("sk-test-prefixed")
    assert s.openai_base_url == "http://localhost:11434/v1"


def test_provider_keys_are_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-hidden")
    s = make_settings()
    assert "sk-ant-test-hidden" not in repr(s)
    assert "sk-ant-test-hidden" not in str(s.model_dump())


def test_empty_provider_key_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    # "ANTHROPIC_API_KEY=" in a .env file means "not set", not "a key that is empty".
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    assert make_settings().anthropic_api_key is None


@pytest.mark.parametrize("value", ["0", "601"])
def test_upstream_timeout_bounds(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("DOORWAY_UPSTREAM_TIMEOUT_SECONDS", value)
    with pytest.raises(ValidationError):
        make_settings()


def test_model_routes_from_env_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOORWAY_MODEL_ROUTES", '{"smart": ["claude-sonnet-5-5", "mock"]}')
    assert make_settings().model_routes == {"smart": ["claude-sonnet-5-5", "mock"]}


def test_empty_policy_dir_means_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    # Compose passes ${DOORWAY_POLICY_DIR:-}, an empty string, when the variable isn't set.
    monkeypatch.setenv("DOORWAY_POLICY_DIR", "")
    assert make_settings().policy_dir is None
    monkeypatch.setenv("DOORWAY_POLICY_DIR", "/etc/doorway/policies")
    assert str(make_settings().policy_dir) == "/etc/doorway/policies"
