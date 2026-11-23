import pytest

from agent_doorway.reliability.retry import RetryPolicy, backoff_delay


def test_delay_grows_exponentially() -> None:
    policy = RetryPolicy(base_seconds=0.2, cap_seconds=10)
    delays = [backoff_delay(policy, attempt, rand=lambda: 1.0) for attempt in (1, 2, 3)]
    assert delays == pytest.approx([0.2, 0.4, 0.8])


def test_delay_capped() -> None:
    policy = RetryPolicy(base_seconds=0.2, cap_seconds=2.0)
    assert backoff_delay(policy, 10, rand=lambda: 1.0) == 2.0


def test_full_jitter_uses_rand() -> None:
    # Full jitter: anywhere between 0 and the exponential delay, so replicas don't retry in step.
    policy = RetryPolicy(base_seconds=0.2, cap_seconds=10)
    assert backoff_delay(policy, 2, rand=lambda: 0.5) == pytest.approx(0.2)
    assert backoff_delay(policy, 2, rand=lambda: 0.0) == 0.0


def test_zero_base_means_no_wait() -> None:
    assert backoff_delay(RetryPolicy(base_seconds=0), 3) == 0.0


def test_defaults() -> None:
    assert RetryPolicy() == RetryPolicy(max_attempts=3, base_seconds=0.2, cap_seconds=2.0)
