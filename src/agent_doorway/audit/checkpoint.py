"""Signed checkpoints: the defence against a full rewrite of the audit table.

A hash chain proves rows weren't changed one at a time, but someone who can write the whole table
can also recompute every hash. So the gateway periodically signs each tenant's chain head with an
Ed25519 key that never goes into Postgres, and appends the signed line to a file kept outside it:

    <checkpoint dir>/<tenant id>.jsonl
    {"tenant_id": ..., "seq": 41, "row_hash": "...", "signed_at": "...Z", "key_id": "...",
     "signature": "<base64>"}

The signature covers the canonical JSON of every other field. ``doorway audit verify`` checks each
line's signature and that the chain still holds the signed hash at that ``seq``. A rewrite can only
go unnoticed for rows written after the latest checkpoint (the window, ADR 0009).
"""

import base64
import fcntl
import hashlib
import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import anyio
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from agent_doorway.audit.chain import ChainReport, Problem
from agent_doorway.audit.log import AuditLog

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Checkpoint:
    tenant_id: str
    seq: int
    row_hash: str
    signed_at: str
    key_id: str
    signature: str  # base64 of the Ed25519 signature


# Stray bytes in a damaged file round-trip exactly, so offsets stay byte-accurate.
BYTES = "surrogateescape"
BROKEN = Checkpoint("", 0, "", "", "", "")  # stands in for a line that isn't a checkpoint


def key_id(public: Ed25519PublicKey) -> str:
    raw = public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return hashlib.sha256(raw).hexdigest()[:16]


def public_path(private_path: Path) -> Path:
    return private_path.with_name(private_path.name + ".pub")


def generate_keypair(path: Path) -> str:
    """Write a new private key (PEM, mode 0600) and its public half beside it (``.pub``).
    Refuses to overwrite: replacing a signing key would orphan every earlier checkpoint."""
    path.parent.mkdir(parents=True, exist_ok=True)
    private = Ed25519PrivateKey.generate()
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(pem)
    public = private.public_key()
    public_path(path).write_bytes(
        public.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    return key_id(public)


def load_signing_key(path: Path) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError(f"{path} is not an Ed25519 private key")
    return key


def load_public_key(path: Path) -> Ed25519PublicKey:
    key = serialization.load_pem_public_key(path.read_bytes())
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError(f"{path} is not an Ed25519 public key")
    return key


def _signed_part(checkpoint: Checkpoint) -> bytes:
    data = {k: v for k, v in asdict(checkpoint).items() if k != "signature"}
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def _file(directory: Path, tenant_id: uuid.UUID) -> Path:
    return directory / f"{tenant_id}.jsonl"


def _parse(line: str) -> Checkpoint:
    try:
        data = json.loads(line)
        return Checkpoint(
            tenant_id=str(data["tenant_id"]),
            seq=int(data["seq"]),
            row_hash=str(data["row_hash"]),
            signed_at=str(data["signed_at"]),
            key_id=str(data["key_id"]),
            signature=str(data["signature"]),
        )
    except (ValueError, KeyError, TypeError):
        return BROKEN


def _complete_lines(text: str) -> list[str]:
    """Lines that end in a newline. A last line without one is a write in progress, or one a
    crash cut short (never fsynced, never finished): not a checkpoint, and not tampering."""
    finished = text[: text.rfind("\n") + 1]
    return [line for line in finished.splitlines() if line.strip()]


def read_checkpoints(directory: Path, tenant_id: uuid.UUID) -> list[Checkpoint]:
    path = _file(directory, tenant_id)
    if not path.exists():
        return []
    return [_parse(line) for line in _complete_lines(path.read_text("utf-8", BYTES))]


def write_checkpoint(
    directory: Path,
    key: Ed25519PrivateKey,
    tenant_id: uuid.UUID,
    seq: int,
    row_hash: str,
    now: datetime,
) -> Checkpoint | None:
    """Sign and append the head; None when the chain is empty or the last line has this seq."""
    if seq == 0:
        return None
    directory.mkdir(parents=True, exist_ok=True)
    unsigned = Checkpoint(
        tenant_id=str(tenant_id),
        seq=seq,
        row_hash=row_hash,
        signed_at=now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        key_id=key_id(key.public_key()),
        signature="",
    )
    signature = base64.b64encode(key.sign(_signed_part(unsigned))).decode()
    checkpoint = Checkpoint(**{**asdict(unsigned), "signature": signature})
    with _file(directory, tenant_id).open("a+", encoding="utf-8", errors=BYTES) as handle:
        # One writer at a time, across processes: read the last line and append under one lock.
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        text = handle.read()
        if not text.endswith("\n") and text:
            # Drop a line a crash cut short (truncate counts bytes, not characters).
            handle.truncate(len(text[: text.rfind("\n") + 1].encode("utf-8", BYTES)))
        lines = _complete_lines(text)
        if lines and _parse(lines[-1]).seq == seq:
            return None
        handle.write(json.dumps(asdict(checkpoint), sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return checkpoint


def check_against_checkpoints(
    tenant_id: uuid.UUID,
    report: ChainReport,
    hashes_at: dict[int, str],
    checkpoints: list[Checkpoint],
    public_key: Ed25519PublicKey,
) -> list[Problem]:
    """``hashes_at``: the chain's row hash at each checkpointed seq, as the verifier saw it."""
    problems: list[Problem] = []
    expected_key = key_id(public_key)
    for checkpoint in checkpoints:
        try:
            if checkpoint.tenant_id != str(tenant_id) or checkpoint.key_id != expected_key:
                raise InvalidSignature
            public_key.verify(base64.b64decode(checkpoint.signature), _signed_part(checkpoint))
        except (InvalidSignature, ValueError):
            problems.append(
                Problem(checkpoint.seq, "bad_signature", "checkpoint line fails its signature")
            )
            continue
        if checkpoint.seq > report.head_seq:
            problems.append(
                Problem(
                    checkpoint.seq,
                    "truncated",
                    f"chain ends at seq {report.head_seq}, before this checkpoint",
                )
            )
        elif hashes_at.get(checkpoint.seq) != checkpoint.row_hash:
            problems.append(
                Problem(
                    checkpoint.seq,
                    "checkpoint_mismatch",
                    "the chain was rewritten: this row's hash differs from the signed one",
                )
            )
    return problems


async def checkpoint_loop(
    audit: AuditLog, directory: Path, key: Ed25519PrivateKey, interval: float
) -> None:
    """Sign every tenant's head, then wait ``interval`` seconds, until cancelled. A failure is a
    warning; the next round tries again."""
    while True:
        try:
            for tenant in await audit.tenants():
                seq, head = await audit.head(tenant)
                await anyio.to_thread.run_sync(
                    write_checkpoint, directory, key, tenant, seq, head, datetime.now(UTC)
                )
        except Exception as error:  # never stop the gateway over a checkpoint
            log.warning("audit checkpoint not written (%s)", type(error).__name__)
        await anyio.sleep(interval)
