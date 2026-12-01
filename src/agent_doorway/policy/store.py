"""Policies read from a directory of YAML files, reloaded when a file changes.

``<tenant-slug>.yaml`` applies to one tenant; ``_default.yaml`` (never a valid slug, so it can't
clash) applies to every tenant without a file; with neither, the built-in default applies.

Hot reload, safely:
- a file is re-checked at most every ``reload_seconds`` (one ``stat`` call; a re-read only when its
  modification time or size changed), so a request never waits on disk for long;
- a bad edit keeps the last good version and logs one ERROR per bad version, so a typo never takes
  the gateway down and never silently means "no rules";
- at startup, ``load_all`` checks every file and refuses to start if one is invalid.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agent_doorway.admin.service import SLUG_PATTERN
from agent_doorway.policy.model import Policy, PolicyError, parse_policy

log = logging.getLogger(__name__)

DEFAULT_FILE = "_default.yaml"
BUILTIN_DEFAULT = Policy()

Signature = tuple[int, int]  # (modification time in ns, size in bytes)


@dataclass
class _Entry:
    policy: Policy | None  # the last good version, or None if there is none
    signature: Signature | None  # the version `policy` was read from
    checked_at: float
    bad_signature: Signature | None = None  # the invalid version already reported


def _read(path: Path) -> Policy:
    """Read and parse one file. Any reason it can't be used becomes a PolicyError."""
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise PolicyError(path.name, "the file is not valid UTF-8") from None
    except OSError as exc:  # unreadable, a directory, or replaced between stat and read
        raise PolicyError(path.name, f"cannot read the file ({type(exc).__name__})") from None
    return parse_policy(text, path.name)


class PolicyStore:
    def __init__(
        self,
        directory: Path | None,
        reload_seconds: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._directory = directory
        self._reload_seconds = reload_seconds
        self._clock = clock
        self._entries: dict[str, _Entry] = {}

    @property
    def directory(self) -> Path | None:
        """Where the policy files are (None: every tenant gets the built-in default)."""
        return self._directory

    def get(self, tenant_slug: str) -> Policy:
        """The policy for a tenant. Never raises: a missing or broken file falls back."""
        directory = self._directory
        if directory is None:
            return BUILTIN_DEFAULT
        # The slug becomes part of a file name, so only real slugs are allowed: "../x", "_default"
        # or "a/b" can never reach a file outside the directory or the default file by name.
        if SLUG_PATTERN.fullmatch(tenant_slug):
            policy = self._load(directory, f"{tenant_slug}.yaml")
            if policy is not None:
                return policy
        return self._load(directory, DEFAULT_FILE) or BUILTIN_DEFAULT

    def load_all(self) -> None:
        """Parse every policy file now and remember it; raise the first PolicyError. For startup.

        Remembering matters: a version that was valid at startup is the "last good" one, so a bad
        edit made before a tenant's first request still falls back to it, not to the default.
        """
        directory = self._directory
        if directory is None:
            return
        if not directory.is_dir():
            # A typo in DOORWAY_POLICY_DIR must stop startup, not quietly mean "no policies".
            raise PolicyError(str(directory), "the policy directory is not a directory")
        now = self._clock()
        for path in sorted(directory.glob("*.yaml")):
            stat = path.stat()
            policy = _read(path)
            signature = (stat.st_mtime_ns, stat.st_size)
            self._entries[path.name] = _Entry(policy=policy, signature=signature, checked_at=now)

    def _load(self, directory: Path, name: str) -> Policy | None:
        now = self._clock()
        entry = self._entries.get(name)
        if entry is not None and now - entry.checked_at < self._reload_seconds:
            return entry.policy
        path = directory / name
        try:
            stat = path.stat()
        except FileNotFoundError:
            self._entries[name] = _Entry(policy=None, signature=None, checked_at=now)
            return None
        signature = (stat.st_mtime_ns, stat.st_size)
        if entry is not None and signature in (entry.signature, entry.bad_signature):
            entry.checked_at = now  # unchanged since we last looked (good or already reported)
            return entry.policy
        last_good = entry.policy if entry is not None else None
        try:
            policy = _read(path)
        except PolicyError as exc:
            state = "keeping the last good version" if last_good else "using the default"
            log.error("invalid policy %s; %s", exc, state)
            self._entries[name] = _Entry(
                policy=last_good,
                signature=entry.signature if entry is not None else None,
                checked_at=now,
                bad_signature=signature,
            )
            return last_good
        self._entries[name] = _Entry(policy=policy, signature=signature, checked_at=now)
        return policy
