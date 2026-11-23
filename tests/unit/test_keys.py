import hashlib

import pytest

from agent_doorway.auth.keys import KEY_PATTERN, generate_key, hash_key, looks_like_key


def test_generated_key_format() -> None:
    key = generate_key()
    assert KEY_PATTERN.fullmatch(key.raw)
    assert looks_like_key(key.raw)


def test_prefix_is_start_of_key() -> None:
    key = generate_key()
    assert key.raw.startswith(key.prefix + "_")
    assert len(key.prefix) == 11  # "dw_" + 8 hex characters


def test_hash_is_sha256_of_raw() -> None:
    key = generate_key()
    assert key.key_hash == hashlib.sha256(key.raw.encode()).hexdigest()
    assert hash_key(key.raw) == key.key_hash


def test_keys_are_unique() -> None:
    raws = {generate_key().raw for _ in range(100)}
    assert len(raws) == 100


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "sk-ant-api03-abcdef",
        "dw_1234abcd_short",
        "dw_1234ABCD_" + "a" * 43,  # prefix hex must be lowercase
        "dw_1234abcd_" + "a" * 44,  # one character too long
        "dw_1234abc_" + "a" * 43,  # prefix one character too short
    ],
)
def test_looks_like_key_rejects_garbage(raw: str) -> None:
    assert not looks_like_key(raw)
