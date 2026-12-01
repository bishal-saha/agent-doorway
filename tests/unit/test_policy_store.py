import logging
from pathlib import Path

import pytest

from agent_doorway.policy.model import Policy, PolicyError
from agent_doorway.policy.store import PolicyStore


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def write(directory: Path, name: str, text: str) -> Path:
    path = directory / name
    path.write_text(text)
    return path


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def store(directory: Path | None, clock: FakeClock) -> PolicyStore:
    return PolicyStore(directory, reload_seconds=2.0, clock=clock)


def test_missing_dir_gives_builtin_default(tmp_path: Path, clock: FakeClock) -> None:
    assert store(None, clock).get("acme") == Policy()
    assert store(tmp_path / "nope", clock).get("acme") == Policy()


def test_tenant_file_used(tmp_path: Path, clock: FakeClock) -> None:
    write(tmp_path, "acme.yaml", "guardrails:\n  level: strict\n")
    assert store(tmp_path, clock).get("acme").guardrails.level == "strict"


def test_default_file_used_when_no_tenant_file(tmp_path: Path, clock: FakeClock) -> None:
    write(tmp_path, "_default.yaml", "guardrails:\n  level: off\n")
    write(tmp_path, "acme.yaml", "guardrails:\n  level: strict\n")
    policies = store(tmp_path, clock)
    assert policies.get("globex").guardrails.level == "off"
    assert policies.get("acme").guardrails.level == "strict"


def test_change_picked_up_after_interval(tmp_path: Path, clock: FakeClock) -> None:
    path = write(tmp_path, "acme.yaml", "guardrails:\n  level: standard\n")
    policies = store(tmp_path, clock)
    assert policies.get("acme").guardrails.level == "standard"
    path.write_text("guardrails:\n  level: strict\n")
    clock.advance(1.0)
    assert policies.get("acme").guardrails.level == "standard"  # not re-checked yet
    clock.advance(1.5)
    assert policies.get("acme").guardrails.level == "strict"


def test_reload_keeps_last_good_on_invalid(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    path = write(tmp_path, "acme.yaml", "guardrails:\n  level: strict\n")
    policies = store(tmp_path, clock)
    assert policies.get("acme").guardrails.level == "strict"
    path.write_text("guardrails:\n  level: paranoid\n")
    caplog.set_level(logging.ERROR, logger="agent_doorway.policy.store")
    for _ in range(3):
        clock.advance(3.0)
        assert policies.get("acme").guardrails.level == "strict"
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1  # once per bad version, not once per request
    assert "acme.yaml" in errors[0].getMessage()


def test_invalid_before_any_good_version_falls_back_to_default(
    tmp_path: Path, clock: FakeClock
) -> None:
    write(tmp_path, "_default.yaml", "guardrails:\n  level: strict\n")
    write(tmp_path, "acme.yaml", "models: [mock\n")
    assert store(tmp_path, clock).get("acme").guardrails.level == "strict"


def test_deleted_file_falls_back(tmp_path: Path, clock: FakeClock) -> None:
    path = write(tmp_path, "acme.yaml", "guardrails:\n  level: strict\n")
    policies = store(tmp_path, clock)
    assert policies.get("acme").guardrails.level == "strict"
    path.unlink()
    clock.advance(3.0)
    assert policies.get("acme") == Policy()


@pytest.mark.parametrize("name", ["../etc/passwd", "_default", "", "ACME", "a/b", "acme.yaml"])
def test_non_slug_names_use_default(tmp_path: Path, clock: FakeClock, name: str) -> None:
    write(tmp_path, "_default.yaml", "guardrails:\n  level: off\n")
    (tmp_path / "etc").mkdir()
    write(tmp_path / "etc", "passwd.yaml", "guardrails:\n  level: strict\n")
    write(tmp_path, "ACME.yaml", "guardrails:\n  level: strict\n")
    assert store(tmp_path, clock).get(name).guardrails.level == "off"


def test_load_all_raises_on_invalid(tmp_path: Path, clock: FakeClock) -> None:
    write(tmp_path, "acme.yaml", "guardrails:\n  level: strict\n")
    write(tmp_path, "globex.yaml", "guardrail: {}\n")
    with pytest.raises(PolicyError) as info:
        store(tmp_path, clock).load_all()
    assert "globex.yaml" in str(info.value)


def test_load_all_accepts_valid_dir(tmp_path: Path, clock: FakeClock) -> None:
    write(tmp_path, "_default.yaml", "version: 1\n")
    write(tmp_path, "acme.yaml", "guardrails:\n  level: strict\n")
    store(tmp_path, clock).load_all()
    store(None, clock).load_all()


def test_bad_edit_before_first_request_keeps_startup_version(
    tmp_path: Path, clock: FakeClock
) -> None:
    path = write(tmp_path, "acme.yaml", 'models: ["mock"]\nguardrails:\n  level: strict\n')
    policies = store(tmp_path, clock)
    policies.load_all()  # startup: the valid version becomes the last good one
    path.write_text("models: [mock\n")
    clock.advance(3.0)
    policy = policies.get("acme")  # first request for acme, after the bad edit
    assert policy.models == ("mock",)
    assert policy.guardrails.level == "strict"


def unreadable(tmp_path: Path, kind: str) -> Path:
    path = tmp_path / "acme.yaml"
    if kind == "bad-utf8":
        path.write_bytes(b"guardrails:\n  level: \xff\xfe strict\n")
    elif kind == "directory":
        path.mkdir()
    return path


@pytest.mark.parametrize("kind", ["bad-utf8", "directory"])
def test_unreadable_file_keeps_last_good(
    tmp_path: Path, clock: FakeClock, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    good = write(tmp_path, "acme.yaml", "guardrails:\n  level: strict\n")
    policies = store(tmp_path, clock)
    policies.load_all()
    good.unlink()
    unreadable(tmp_path, kind)
    caplog.set_level(logging.ERROR, logger="agent_doorway.policy.store")
    for _ in range(2):
        clock.advance(3.0)
        assert policies.get("acme").guardrails.level == "strict"
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


@pytest.mark.parametrize("kind", ["bad-utf8", "directory"])
def test_load_all_rejects_unreadable_file(tmp_path: Path, clock: FakeClock, kind: str) -> None:
    unreadable(tmp_path, kind)
    with pytest.raises(PolicyError) as info:
        store(tmp_path, clock).load_all()
    assert "acme.yaml" in str(info.value)


def test_load_all_rejects_missing_directory(tmp_path: Path, clock: FakeClock) -> None:
    # A typo in DOORWAY_POLICY_DIR must stop startup, not silently mean "no policies".
    with pytest.raises(PolicyError) as info:
        store(tmp_path / "polices", clock).load_all()
    assert "not a directory" in str(info.value)
