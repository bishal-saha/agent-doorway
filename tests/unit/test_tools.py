"""`tools/fetch-tools`: pinned dev tools, verified by sha256, unpacked to one binary each."""

import hashlib
import importlib.machinery
import importlib.util
import io
import re
import tarfile
from datetime import date, timedelta
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path.cwd()


def load() -> ModuleType:
    script = str(REPO / "tools" / "fetch-tools")
    loader = importlib.machinery.SourceFileLoader("fetch_tools", script)
    spec = importlib.util.spec_from_loader("fetch_tools", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


ft = load()
HOSTS = {
    "helm": "get.helm.sh",
    "kind": "github.com",
    "kubectl": "dl.k8s.io",
    "k6": "github.com",
    "asciinema": "github.com",
    "agg": "github.com",
}


def test_manifest_is_pinned() -> None:
    manifest = ft.load_manifest(REPO / "tools" / "tools.toml")
    assert set(manifest.tools) == set(HOSTS)
    for name, tool in manifest.tools.items():
        assert re.fullmatch(r"v?\d+\.\d+\.\d+", tool.version), name
        assert re.fullmatch(r"[0-9a-f]{64}", tool.sha256), name
        assert tool.url.startswith(f"https://{HOSTS[name]}/"), name
        assert tool.published <= manifest.checked - timedelta(days=14), name


class FakeOpener:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.calls = 0

    def __call__(self, url: str) -> io.BytesIO:
        self.calls += 1
        return io.BytesIO(self.payload)


def tool(payload: bytes, **extra: object) -> object:
    values = {
        "name": "demo",
        "version": "1.0.0",
        "url": "https://github.com/x/y",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "published": date(2026, 1, 1),
        "member": None,
    }
    values.update(extra)
    return ft.Tool(**values)


def test_fetch_rejects_bad_checksum(tmp_path: Path) -> None:
    wanted = tool(b"the real binary")
    with pytest.raises(ft.ChecksumMismatch):
        ft.fetch(wanted, tmp_path, opener=FakeOpener(b"something else"))
    assert not (tmp_path / "bin" / "demo").exists()
    assert not any(p.is_file() for p in tmp_path.rglob("*"))  # no partial download left


def test_fetch_is_idempotent(tmp_path: Path) -> None:
    payload = b"#!/bin/sh\necho demo\n"
    opener = FakeOpener(payload)
    first = ft.fetch(tool(payload), tmp_path, opener=opener)
    second = ft.fetch(tool(payload), tmp_path, opener=opener)
    assert first == second == tmp_path / "bin" / "demo"
    assert opener.calls == 1
    assert first.stat().st_mode & 0o111


def test_fetch_unpacks_only_the_binary(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in (("pkg/demo", b"binary"), ("pkg/README.md", b"docs"), ("../evil", b"x")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    payload = buffer.getvalue()
    path = ft.fetch(tool(payload, member="pkg/demo"), tmp_path, opener=FakeOpener(payload))
    assert path.read_bytes() == b"binary"
    assert sorted(p.name for p in (tmp_path / "bin").iterdir()) == ["demo"]
    assert not (tmp_path.parent / "evil").exists()
