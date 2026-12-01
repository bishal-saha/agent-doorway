"""The audit hash chain, as pure functions.

Each tenant has one chain. Every row holds the hash of the row before it (``prev_hash``; the first
row points at ``GENESIS``) and its own hash, computed over its canonical JSON:

    row_hash = sha256(prev_hash + "\\n" + canonical_json(row)).hexdigest()

Canonical JSON is fixed down to the byte (sorted keys, no spaces, UTC times with microseconds,
UUIDs in lower case), so anyone can recompute a hash from the stored row. Floats are refused: a
float can print differently on another machine, and money here is integers anyway.

``verify_chain`` walks the rows in ``seq`` order and names each row that breaks the chain. Rows
hold hashes of the prompt and response, never their text.
"""

import hashlib
import json
import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

GENESIS = "0" * 64

AuditEventName = Literal[
    "call.start",
    "call.end",
    "request.refused",
    "tool.start",
    "tool.end",
    "tool.refused",
    "bodies.purged",
]
STARTS = frozenset({"call.start", "tool.start"})
ENDS = frozenset({"call.end", "tool.end"})

ProblemKind = Literal[
    "hash_mismatch",  # the row's content changed after it was written
    "link_broken",  # prev_hash doesn't match the row before it
    "seq_gap",  # a row is missing (deleted)
    "truncated",  # the chain ends before a signed checkpoint's seq
    "checkpoint_mismatch",  # the row at a checkpoint's seq has a different hash (a rewrite)
    "bad_signature",  # a checkpoint line fails its signature
]


@dataclass(frozen=True)
class AuditRow:
    id: uuid.UUID
    tenant_id: uuid.UUID
    seq: int
    created_at: datetime
    event: str
    call_id: uuid.UUID | None = None  # shared by a call's start and end rows
    team_id: uuid.UUID | None = None
    key_prefix: str | None = None
    task_id: str | None = None
    requested_model: str | None = None
    provider: str | None = None
    model: str | None = None
    attempts: int | None = None
    fallback: bool | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_micros: int | None = None
    latency_ms: int | None = None
    status_code: int | None = None
    action: str | None = None  # allow | block | flag
    rules: tuple[str, ...] = ()
    tool: str | None = None
    server: str | None = None
    prompt_sha256: str | None = None
    response_sha256: str | None = None
    detail: str | None = None  # short and value-free, such as a purge's filter and count
    prev_hash: str = GENESIS
    row_hash: str = ""


@dataclass(frozen=True)
class Problem:
    seq: int
    kind: ProblemKind
    detail: str


@dataclass
class ChainReport:
    rows: int = 0
    head_seq: int = 0
    head_hash: str = GENESIS
    problems: list[Problem] = field(default_factory=list)
    unfinished: list[uuid.UUID] = field(default_factory=list)  # calls with a start and no end

    @property
    def ok(self) -> bool:
        return not self.problems


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("audit times must carry a time zone")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _plain(value: Any) -> Any:
    if isinstance(value, float):
        raise TypeError("floats are not allowed in audit rows")
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return _timestamp(value)
    return value


def canonical_json(row: AuditRow) -> bytes:
    """The bytes a row's hash covers: every field except ``row_hash``."""
    data = {name: _plain(value) for name, value in asdict(row).items() if name != "row_hash"}
    data["rules"] = sorted(row.rules)
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def row_hash(prev_hash: str, row: AuditRow) -> str:
    return hashlib.sha256(prev_hash.encode() + b"\n" + canonical_json(row)).hexdigest()


class ChainVerifier:
    """Checks rows one at a time, in ``seq`` order, so a long chain never has to fit in memory."""

    def __init__(self) -> None:
        self._report = ChainReport()
        self._expected_seq = 1
        self._prev = GENESIS
        self._open_calls: dict[uuid.UUID, datetime] = {}

    def add(self, row: AuditRow) -> None:
        report = self._report
        report.rows += 1
        if row.seq != self._expected_seq:
            # A missing row also breaks the link; the gap is the one problem to report.
            report.problems.append(
                Problem(row.seq, "seq_gap", f"expected seq {self._expected_seq}")
            )
        elif row.prev_hash != self._prev:
            report.problems.append(
                Problem(row.seq, "link_broken", "prev_hash doesn't match the row before")
            )
        if row_hash(row.prev_hash, row) != row.row_hash:
            report.problems.append(
                Problem(row.seq, "hash_mismatch", "the row changed after it was written")
            )
        if row.call_id is not None and row.event in STARTS:
            self._open_calls[row.call_id] = row.created_at
        elif row.call_id is not None and row.event in ENDS:
            self._open_calls.pop(row.call_id, None)
        self._expected_seq, self._prev = row.seq + 1, row.row_hash
        report.head_seq, report.head_hash = row.seq, row.row_hash

    def finish(self, *, now: datetime, grace: timedelta) -> ChainReport:
        """Calls started more than ``grace`` ago with no end row are listed as unfinished: a
        warning (the answer may have gone out unrecorded), not tampering."""
        self._report.unfinished = [
            call for call, at in self._open_calls.items() if now - at > grace
        ]
        return self._report


def verify_chain(rows: Iterable[AuditRow], *, now: datetime, grace: timedelta) -> ChainReport:
    """Check rows given in ``seq`` order (see ``ChainVerifier``)."""
    verifier = ChainVerifier()
    for row in rows:
        verifier.add(row)
    return verifier.finish(now=now, grace=grace)
