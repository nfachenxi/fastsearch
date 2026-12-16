"""binaries: pinned-checksum downloads, safe extraction, version gate, resolution order.

All HTTP fetches are monkeypatched; nothing here touches the network.
"""
import hashlib
import io
import subprocess
import zipfile
from pathlib import Path

import pytest

from fastsearch_mcp import binaries as B

VERSION = "10.5.2"
TARGET = "x86_64-pc-windows-test"  # contains "windows" so download() picks the .zip flavor
URL = f"https://github.com/sharkdp/fd/releases/download/v{VERSION}/fd-v{VERSION}-{TARGET}.zip"


def make_zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.fixture()
def fake_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FASTSEARCH_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("FASTSEARCH_FD_VERSION", VERSION)
    for key in ("FASTSEARCH_FD_PATH", "FASTSEARCH_NO_DOWNLOAD", "FASTSEARCH_GITHUB_MIRROR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(B, "_targets", lambda: [TARGET])
    return Path(tmp_path / "cache")


def pin_manifest(monkeypatch, blob: bytes, sha256: str | None = None, version: str = VERSION) -> None:
    monkeypatch.setattr(B, "_manifest", lambda: [
        {"tool": "fd", "version": version,
         "downloads": [{"url": URL, "sha256": sha256 or hashlib.sha256(blob).hexdigest()}]}])


def test_download_verifies_sha256_and_extracts(fake_env, monkeypatch):
    blob = make_zip({f"fd-v{VERSION}-{TARGET}/fd.exe": b"binary"})
    pin_manifest(monkeypatch, blob)
    seen = []
    monkeypatch.setattr(B, "_http_get", lambda u, timeout=60: (seen.append(u), blob)[1])
    dest = B.download(B.FD)
    assert seen == [URL]
    assert dest.read_bytes() == b"binary"
    assert dest.parent == fake_env / f"fd-{VERSION}"
    assert not list(fake_env.rglob(".fd-*"))


def test_download_mirror_keeps_pinned_checksum(fake_env, monkeypatch):
    monkeypatch.setenv("FASTSEARCH_GITHUB_MIRROR", "https://mirror.example/")
    blob = make_zip({f"fd-v{VERSION}-{TARGET}/fd.exe": b"binary"})
    pin_manifest(monkeypatch, blob)
    seen = []
    monkeypatch.setattr(B, "_http_get", lambda u, timeout=60: (seen.append(u), blob)[1])
    dest = B.download(B.FD)
    assert seen == ["https://mirror.example/" + URL]
    assert dest.read_bytes() == b"binary"


def test_download_sha_mismatch_raises_and_leaves_no_trace(fake_env, monkeypatch):
    blob = make_zip({f"fd-v{VERSION}-{TARGET}/fd.exe": b"binary"})
    pin_manifest(monkeypatch, blob, sha256="0" * 64)
    monkeypatch.setattr(B, "_http_get", lambda u, timeout=60: blob)
    with pytest.raises(B.BinaryNotFound, match="sha256 mismatch"):
        B.download(B.FD)
    assert not (fake_env / f"fd-{VERSION}" / "fd.exe").exists()
    assert not list(fake_env.rglob(".fd-*"))


def test_download_missing_exe_leaves_no_temp_file(fake_env, monkeypatch):
    blob = make_zip({"docs/readme.txt": b"no exe here"})
    pin_manifest(monkeypatch, blob)
    monkeypatch.setattr(B, "_http_get", lambda u, timeout=60: blob)
    with pytest.raises(B.BinaryNotFound, match="not found inside archive"):
        B.download(B.FD)
    assert not list(fake_env.rglob(".fd-*"))


def test_download_rejects_path_traversal(fake_env, monkeypatch):
    blob = make_zip({"../escape/fd.exe": b"evil"})
    pin_manifest(monkeypatch, blob)
    monkeypatch.setattr(B, "_http_get", lambda u, timeout=60: blob)
    with pytest.raises(B.BinaryNotFound, match="not found inside archive"):
        B.download(B.FD)
    assert not list(fake_env.rglob(".fd-*"))
    assert not (fake_env.parent / "escape").exists()


def test_download_requires_pinned_version(fake_env, monkeypatch):
    monkeypatch.setenv("FASTSEARCH_FD_VERSION", "9.9.9")
    with pytest.raises(B.BinaryNotFound, match="No pinned download"):
        B.download(B.FD)


def test_unpinned_target_is_never_downloaded(fake_env, monkeypatch):
    blob = make_zip({f"fd-v{VERSION}-{TARGET}/fd.exe": b"binary"})
    pin_manifest(monkeypatch, blob)
    monkeypatch.setattr(B, "_targets", lambda: ["x86_64-other"])  # no checksum for this one
    monkeypatch.setattr(B, "_http_get", lambda u, timeout=60: (_ for _ in ()).throw(AssertionError("network!")))
    with pytest.raises(B.BinaryNotFound, match="no pinned SHA256"):
        B.download(B.FD)


# ---------------------------------------------------------------- version gate

def test_version_ok_gate(monkeypatch):
    for out, expected in (("fd 10.5.2", True), ("fdfind 8.6.0", False), ("no numbers", False)):
        monkeypatch.setattr(B, "run_tool_version", lambda p, timeout=5.0, out=out: out)
        assert B._version_ok("fake", B.FD) is expected


def test_version_ok_survives_timeout(monkeypatch):
    def boom(p, timeout=5.0):
        raise subprocess.TimeoutExpired(["fd"], timeout)

    monkeypatch.setattr(B, "run_tool_version", boom)
    assert B._version_ok("fake", B.FD) is False


# ---------------------------------------------------------------- resolution order

def test_resolution_order(tmp_path, monkeypatch):
    exe = tmp_path / "fd.exe"
    exe.write_bytes(b"")
    cache = tmp_path / "cache"
    monkeypatch.setenv("FASTSEARCH_CACHE_DIR", str(cache))
    monkeypatch.setenv("FASTSEARCH_FD_VERSION", B.DEFAULT_FD_VERSION)
    monkeypatch.delenv("FASTSEARCH_FD_PATH", raising=False)
    monkeypatch.setattr(B, "IS_WINDOWS", False)  # ignore any dev-only bundled copy
    monkeypatch.setattr(B, "run_tool_version", lambda p, timeout=5.0: "fd 10.5.2")

    # 1. explicit env var wins
    monkeypatch.setenv("FASTSEARCH_FD_PATH", str(exe))
    assert B.find_existing(B.FD) == str(exe)
    # ... but must exist
    monkeypatch.setenv("FASTSEARCH_FD_PATH", str(tmp_path / "missing.exe"))
    with pytest.raises(B.BinaryNotFound, match="does not exist"):
        B.find_existing(B.FD)
    monkeypatch.delenv("FASTSEARCH_FD_PATH")

    # 2. PATH (version ok)
    monkeypatch.setattr(B.shutil, "which", lambda name: str(exe) if name == "fd" else None)
    assert B.find_existing(B.FD) == str(exe)

    # 3. outdated PATH binary is skipped; the local cache copy is used instead
    monkeypatch.setattr(B, "run_tool_version", lambda p, timeout=5.0: "fd 8.0.0")
    cached = cache / f"fd-{B.DEFAULT_FD_VERSION}" / ("fd" + B.EXE)
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"")
    assert B.find_existing(B.FD) == str(cached)

    # 4. nothing anywhere -> None (caller decides whether to download)
    cached.unlink()
    assert B.find_existing(B.FD) is None
