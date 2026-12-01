"""Body capture: off (hashes only), redacted, or full, per tenant; kept for a retention period,
purgeable on request, and never needed by `audit verify` (the chain holds only hashes)."""

import hashlib
import json
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import anyio
import pytest
from fastapi.testclient import TestClient

from agent_doorway.audit.bodies import (
    CapturedBody,
    MemoryBodyStore,
    purge_loop,
    redact_body,
)
from agent_doorway.audit.chain import verify_chain
from agent_doorway.audit.log import MemoryAuditLog
from agent_doorway.auth.principal import Principal
from agent_doorway.policy.model import PolicyError, parse_policy

CHAT = "/v1/chat/completions"
EMAIL, CARD = "ana@example.com", "4242 4242 4242 4242"
TICKET = f"Refund order KO-7 to my card {CARD}, reply to {EMAIL}"
BODY = {"model": "mock", "messages": [{"role": "user", "content": TICKET}]}
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def capture_policy(level: str, days: int = 30) -> dict[str, str]:
    return {"acme": f"bodies:\n  capture: {level}\n  retention_days: {days}\n"}


def call(
    make_client: Callable[..., TestClient],
    headers: dict[str, str],
    level: str,
    body: dict[str, object] = BODY,
    task: str = "ticket-1",
) -> tuple[MemoryAuditLog, MemoryBodyStore, bytes, bytes]:
    log = MemoryAuditLog()
    store = MemoryBodyStore(log)
    client = make_client(audit=log, bodies=store, policies=capture_policy(level))
    raw = json.dumps(body).encode()
    response = client.post(
        CHAT,
        content=raw,
        headers={**headers, "Content-Type": "application/json", "X-Task-Id": task},
    )
    assert response.status_code == 200
    return log, store, raw, response.content


def test_off_stores_nothing(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    _, store, _, _ = call(make_client, auth_headers, "off")
    assert store.bodies == []


def test_off_is_the_default(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    store = MemoryBodyStore(MemoryAuditLog())
    make_client(bodies=store).post(CHAT, json=BODY, headers=auth_headers)
    assert store.bodies == []


def test_full_stores_exact_bytes_matching_audit_hash(
    make_client: Callable[..., TestClient],
    auth_headers: dict[str, str],
    test_principal: Principal,
) -> None:
    log, store, raw, answer = call(make_client, auth_headers, "full")
    end = log._chains[test_principal.tenant_id][-1]
    request, response = sorted(store.bodies, key=lambda b: b.part)
    assert (request.part, response.part) == ("request", "response")
    assert request.content.encode() == raw and response.content.encode() == answer
    assert request.sha256 == end.prompt_sha256 == hashlib.sha256(raw).hexdigest()
    assert response.sha256 == end.response_sha256
    assert request.call_id == end.call_id and request.task_id == "ticket-1"
    assert request.level == "full"
    assert request.expires_at - request.captured_at == timedelta(days=30)


def test_redacted_masks_email_card_in_json_and_sse() -> None:
    plain = json.dumps({"messages": [{"content": TICKET}]})
    out = redact_body(plain, sse=False)
    assert EMAIL not in out and CARD not in out
    assert "[REDACTED:email]" in out and "[REDACTED:card]" in out
    stream = (
        f"data: {json.dumps({'delta': {'content': 'mail ' + EMAIL}})}\n\n"
        "event: ping\n\n"
        "data: [DONE]\n\n"
    )
    redacted = redact_body(stream, sse=True)
    assert EMAIL not in redacted
    assert "event: ping" in redacted and "data: [DONE]" in redacted


def test_redacted_keeps_json_valid() -> None:
    plain = json.dumps({"messages": [{"content": TICKET}], "n": 1})
    assert json.loads(redact_body(plain, sse=False))["n"] == 1


def test_redacted_text_that_is_not_json_still_redacted() -> None:
    assert EMAIL not in redact_body(f"oops {EMAIL}", sse=False)


def test_redacted_request_path(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    _, store, raw, _ = call(make_client, auth_headers, "redacted")
    request = next(b for b in store.bodies if b.part == "request")
    assert request.level == "redacted"
    assert EMAIL not in request.content and CARD not in request.content
    assert request.sha256 == hashlib.sha256(raw).hexdigest()  # the original's hash, for proof


def test_stream_full_capture_matches_bytes_sent(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    _, store, _, answer = call(make_client, auth_headers, "full", {**BODY, "stream": True})
    response = next(b for b in store.bodies if b.part == "response")
    assert response.content.encode() == answer


@pytest.mark.parametrize("bare", ["off", "Off"])
def test_bare_off_in_yaml(bare: str) -> None:
    policy = parse_policy(f"bodies:\n  capture: {bare}\n", "acme.yaml")
    assert policy.bodies.capture == "off"


def test_capture_default_off_30_days() -> None:
    policy = parse_policy("version: 1\n", "acme.yaml")
    assert (policy.bodies.capture, policy.bodies.retention_days) == ("off", 30)


@pytest.mark.parametrize("days", [0, 3651, -1])
def test_retention_bounds(days: int) -> None:
    with pytest.raises(PolicyError):
        parse_policy(f"bodies:\n  capture: full\n  retention_days: {days}\n", "acme.yaml")


def body(tenant: uuid.UUID, task: str, captured: datetime, days: int = 30) -> CapturedBody:
    return CapturedBody(
        tenant_id=tenant,
        call_id=uuid.uuid4(),
        task_id=task,
        part="request",
        level="full",
        sha256="a" * 64,
        content="x",
        captured_at=captured,
        expires_at=captured + timedelta(days=days),
    )


@pytest.mark.anyio
async def test_purge_scoped_to_tenant_and_task() -> None:
    acme, globex = uuid.uuid4(), uuid.uuid4()
    store = MemoryBodyStore(MemoryAuditLog())
    await store.save([body(acme, "t-1", NOW), body(acme, "t-2", NOW), body(globex, "t-1", NOW)])
    assert await store.purge(acme, "t-1", None) == 1
    assert sorted((b.tenant_id == acme, b.task_id) for b in store.bodies) == [
        (False, "t-1"),
        (True, "t-2"),
    ]
    assert await store.purge(acme, None, None) == 1
    assert [b.tenant_id for b in store.bodies] == [globex]


@pytest.mark.anyio
async def test_purge_before_date() -> None:
    acme = uuid.uuid4()
    store = MemoryBodyStore(MemoryAuditLog())
    await store.save([body(acme, "old", NOW - timedelta(days=3)), body(acme, "new", NOW)])
    assert await store.purge(acme, None, date(2026, 11, 30)) == 1
    assert [b.task_id for b in store.bodies] == ["new"]


@pytest.mark.anyio
async def test_purge_appends_bodies_purged_row() -> None:
    acme = uuid.uuid4()
    log = MemoryAuditLog()
    store = MemoryBodyStore(log)
    await store.save([body(acme, "t-1", NOW), body(acme, "t-1", NOW)])
    await store.purge(acme, "t-1", None)
    (row,) = log._chains[acme]
    assert row.event == "bodies.purged"
    assert row.detail == "task_id=t-1 before=* count=2"
    assert row.task_id == "t-1"


@pytest.mark.anyio
async def test_expired_purged_by_loop() -> None:
    acme = uuid.uuid4()
    log = MemoryAuditLog()
    store = MemoryBodyStore(log)
    old = datetime.now(UTC) - timedelta(days=2)
    await store.save([body(acme, "old", old, days=1), body(acme, "fresh", datetime.now(UTC))])
    with anyio.move_on_after(0.2):
        await purge_loop(store, interval=0.05)
    assert [b.task_id for b in store.bodies] == ["fresh"]
    assert [r.detail for r in log._chains[acme]] == ["expired count=1"]


def test_verify_green_after_purge(
    make_client: Callable[..., TestClient],
    auth_headers: dict[str, str],
    test_principal: Principal,
) -> None:
    log, store, _, _ = call(make_client, auth_headers, "full")
    assert anyio.run(store.purge, test_principal.tenant_id, None, None) == 2
    assert store.bodies == []
    rows = log._chains[test_principal.tenant_id]
    assert [r.event for r in rows] == ["call.start", "call.end", "bodies.purged"]
    assert verify_chain(rows, now=datetime.now(UTC), grace=timedelta(hours=1)).ok


class BrokenStore(MemoryBodyStore):
    async def save(self, bodies: list[CapturedBody]) -> None:
        raise ConnectionError("database gone")


def test_capture_failure_is_fail_open(
    make_client: Callable[..., TestClient],
    auth_headers: dict[str, str],
    test_principal: Principal,
) -> None:
    log = MemoryAuditLog()
    client = make_client(audit=log, bodies=BrokenStore(log), policies=capture_policy("full"))
    assert client.post(CHAT, json=BODY, headers=auth_headers).status_code == 200
    events = [r.event for r in log._chains[test_principal.tenant_id]]
    assert events == ["call.start", "call.end"]


def test_redacted_stream_catches_pii_split_across_deltas() -> None:
    # Models stream a few characters at a time: no single event holds the whole email or card
    # (review, Important 2). Both API shapes.
    pieces = ["Contact jo", "@example", ".com or card 4242 4242", " 4242 4242", " thanks"]
    openai = "".join(
        f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'content': p}}]})}\n\n"
        for p in pieces
    )

    def text_delta(piece: str) -> str:
        delta = {"type": "text_delta", "text": piece}
        event = {"type": "content_block_delta", "index": 0, "delta": delta}
        return f"event: content_block_delta\ndata: {json.dumps(event)}\n\n"

    anthropic = "".join(text_delta(p) for p in pieces)
    for stream in (openai + "data: [DONE]\n\n", anthropic):
        out = redact_body(stream, sse=True)
        assert "example.com" not in out and "4242" not in out, out
        assert "[REDACTED:email]" in out and "[REDACTED:card]" in out
        assert "thanks" in out
