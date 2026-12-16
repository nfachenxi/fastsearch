"""decompile: snapshot per DLL hash + decompiler version, cache hits, failure cleanup,
bundled-decompiler resolution. Uses a fake ilspycmd except for the real smoke test."""
import glob
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fastsearch_mcp import decompile as D, search as S


FAKE = r'''
import os, sys, time
args = sys.argv[1:]
out, dll = args[args.index("-o") + 1], args[-1]
with open(os.environ["FAKE_ILSPY_LOG"], "a") as fh:
    fh.write(dll + "\n")
mode = os.environ.get("FAKE_ILSPY_MODE", "")
if mode == "fail":
    open(os.path.join(out, "partial.cs"), "w").close()
    sys.exit(3)
os.makedirs(os.path.join(out, "Ns"))
os.makedirs(os.path.join(out, "Sub"))
files = {"PlayerController.cs": "public class PlayerController\n{\n}\n", "Ns/Other.cs": "class Other {}\n",
         "Dup.cs": "class Dup {}\n", "Sub/Dup.cs": "class Dup {}\n"}
for name, text in files.items():
    with open(os.path.join(out, name), "w") as fh:
        fh.write(text)
'''


def write_fake(bin_dir, version="1.0.0.0"):
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "fake_ilspy.py"
    script.write_text(FAKE)
    # --version answers before anything else; "hang" spins inside cmd.exe itself so the
    # stub stays one process, like the real ilspycmd.exe.
    cmd = bin_dir / "ilspycmd.cmd"
    cmd.write_text(
        f'@if "%1"=="--version" (echo ilspycmd: {version}& exit /b 0)\r\n'
        '@if "%FAKE_ILSPY_MODE%"=="hang" goto hang\r\n'
        f'@"{sys.executable}" "{script}" %*\r\n@exit /b %errorlevel%\r\n:hang\r\n@goto hang\r\n')
    return cmd


@pytest.fixture()
def fake(tmp_path, monkeypatch):
    monkeypatch.setenv(D.PATH_ENV, str(write_fake(tmp_path / "bin")))
    log = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_ILSPY_LOG", str(log))
    dll = tmp_path / "Game.dll"
    dll.write_bytes(b"v1")
    return dll, (lambda: log.read_text().splitlines() if log.exists() else [])


def test_export_once_then_cached(fake):
    dll, calls = fake
    first = D.decompile(str(dll), "PlayerController")
    assert "exported in" in first and "public class PlayerController" in first
    assert "ilspycmd 1.0.0.0" in first and "-ilspy1.0.0.0" in first
    second = D.decompile(str(dll), "PlayerController")
    assert "cached" in second and "public class PlayerController" in second
    assert len(calls()) == 1


def test_new_dll_version_gets_new_snapshot(fake):
    dll, calls = fake
    a = D.decompile(str(dll)).splitlines()[1]
    dll.write_bytes(b"v2")
    b = D.decompile(str(dll)).splitlines()[1]
    assert a != b and len(calls()) == 2
    assert len([p for p in D.snapshot_root().iterdir()]) == 2


def test_new_decompiler_version_gets_new_snapshot(fake, tmp_path, monkeypatch):
    dll, calls = fake
    D.decompile(str(dll))
    monkeypatch.setenv(D.PATH_ENV, str(write_fake(tmp_path / "bin2", version="2.0.0.0")))
    out = D.decompile(str(dll))
    assert "exported in" in out and "-ilspy2.0.0.0" in out and len(calls()) == 2


def test_snapshot_listing_and_type_lookup(fake):
    dll, _ = fake
    out = D.decompile(str(dll))
    assert "4 .cs files" in out and "search_text" in out
    assert "class Other" in D.decompile(str(dll), "Ns.Other")
    assert "2 files named Dup.cs" in D.decompile(str(dll), "Dup")
    assert "No file named Missing.cs" in D.decompile(str(dll), "Missing")


def test_failed_export_leaves_nothing(fake, monkeypatch):
    dll, _ = fake
    monkeypatch.setenv("FAKE_ILSPY_MODE", "fail")
    with pytest.raises(S.SearchError) as e:
        D.decompile(str(dll))
    assert e.value.code == "decompile_failed"
    assert list(D.snapshot_root().iterdir()) == []


def test_timeout_leaves_nothing(fake, monkeypatch):
    dll, _ = fake
    monkeypatch.setenv("FAKE_ILSPY_MODE", "hang")
    monkeypatch.setattr(D, "EXPORT_TIMEOUT", 0.5)
    started = time.perf_counter()
    with pytest.raises(S.SearchError) as e:
        D.decompile(str(dll))
    assert time.perf_counter() - started < 3
    assert e.value.code == "decompile_timeout"
    assert list(D.snapshot_root().iterdir()) == []


def test_bad_inputs(fake, tmp_path, monkeypatch):
    dll, _ = fake
    txt = tmp_path / "a.txt"
    txt.write_text("x")
    with pytest.raises(S.SearchError) as e:
        D.decompile(str(txt))
    assert e.value.code == "not_dll"
    monkeypatch.setenv(D.PATH_ENV, str(tmp_path / "missing.exe"))
    with pytest.raises(S.SearchError) as e:
        D.decompile(str(dll))
    assert e.value.code == "ilspycmd_missing"


def test_resolution_order(tmp_path, monkeypatch):
    monkeypatch.delenv(D.PATH_ENV, raising=False)
    path_cmd = write_fake(tmp_path / "onpath")
    monkeypatch.setenv("PATH", str(tmp_path / "onpath"))
    bundled = tmp_path / "bundled" / "ilspycmd.exe"
    monkeypatch.setattr(D, "BUNDLED", bundled)
    assert os.path.samefile(D.find_ilspycmd(), path_cmd)  # no bundled copy: PATH
    bundled.parent.mkdir()
    bundled.write_bytes(b"")
    assert D.find_ilspycmd() == str(bundled)  # bundled copy wins over PATH
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(D, "BUNDLED", tmp_path / "none.exe")
    with pytest.raises(S.SearchError) as e:
        D.find_ilspycmd()
    assert e.value.code == "ilspycmd_missing"


def _managed_dll():
    pattern = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "dotnet", "shared",
                           "Microsoft.NETCore.App", "*", "System.Collections.Immutable.dll")
    return next(iter(sorted(glob.glob(pattern))), None)


@pytest.mark.skipif(not D.BUNDLED.is_file(), reason="run scripts/bundle.py fetch . first")
@pytest.mark.skipif(_managed_dll() is None, reason="no .NET assembly on this machine to decompile")
def test_bundled_ilspycmd_smoke(monkeypatch):
    monkeypatch.delenv(D.PATH_ENV, raising=False)
    out = D.decompile(_managed_dll(), "ImmutableArray")
    assert "ilspycmd 11.2.0.10050" in out and "static class ImmutableArray" in out


# ---------------------------------------------------------------- cache hygiene

def test_streaming_hash_matches_hashlib(fake):
    import hashlib
    dll, _ = fake
    dll.write_bytes(os.urandom(3 << 20))  # larger than one 1 MB chunk
    assert D._sha256(str(dll)) == hashlib.sha256(dll.read_bytes()).hexdigest()


def test_max_cache_bytes_parsing(monkeypatch):
    monkeypatch.delenv("FASTSEARCH_DECOMPILE_MAX_BYTES", raising=False)
    assert D.max_cache_bytes() == D.DEFAULT_MAX_CACHE_BYTES
    monkeypatch.setenv("FASTSEARCH_DECOMPILE_MAX_BYTES", "500M")
    assert D.max_cache_bytes() == 500 * (1 << 20)
    monkeypatch.setenv("FASTSEARCH_DECOMPILE_MAX_BYTES", "junk!")
    assert D.max_cache_bytes() == D.DEFAULT_MAX_CACHE_BYTES


def test_is_managed_snapshot_matches_only_our_export_names(tmp_path):
    good = ["Game-0123456abcde-ilspy11.2.0.10050", "Game-0123456abcde-vineflower1.11.2",
            "Game-0123456abcde-cfr0.152.0", "a-b-0123456abcde-ilspy1"]
    bad = ["notes-cfr-backup", "my-ilspy-notes", "unrelated-stuff", "Old-dead-ilspy0",
           "Game-0123456abcd-ilspy1", "Game-0123456abcdeG-ilspy1"]
    for name in good:
        d = tmp_path / name
        d.mkdir()
        assert D._is_managed_snapshot(d), name
    for name in bad:
        d = tmp_path / name
        d.mkdir()
        assert not D._is_managed_snapshot(d), name


def test_tmp_cleanup_scope_and_timing(fake):
    dll, _ = fake
    root = D.snapshot_root()
    root.mkdir(parents=True, exist_ok=True)
    stale = root / (D.TMP_PREFIX + "crashed" + ".tmp")
    stale.mkdir()
    (stale / "junk.cs").write_text("x")
    old = time.time() - D.STALE_TMP_AGE - 60
    os.utime(stale, (old, old))
    active = root / (D.TMP_PREFIX + "running" + ".tmp")   # .NET export in progress: keep
    active.mkdir()
    (active / "busy.cs").write_text("x")
    java_active = root / (D.TMP_PREFIX + "java" + ".tmp")  # 400 s into a 600 s Java export: keep
    java_active.mkdir()
    (java_active / "busy.java").write_text("x")
    mid = time.time() - 400
    os.utime(java_active, (mid, mid))
    unrelated = root / "user-notes"                       # not ours: never touched
    unrelated.mkdir()
    D.decompile(str(dll))
    assert not stale.exists()
    assert active.is_dir() and java_active.is_dir()
    assert unrelated.is_dir()


def test_cache_limit_only_evicts_managed_snapshots(fake, monkeypatch):
    dll, _ = fake
    root = D.snapshot_root()
    root.mkdir(parents=True, exist_ok=True)
    managed = root / "Old-dead-0123456abcde-ilspy0"
    unrelated = [root / "unrelated-stuff", root / "notes-cfr-backup", root / "my-ilspy-notes"]
    for d in [managed, *unrelated]:
        d.mkdir()
        (d / "x.cs").write_text("x" * 500)
    os.utime(managed, (1_000_000, 1_000_000))
    monkeypatch.setenv("FASTSEARCH_DECOMPILE_MAX_BYTES", "100")
    D.decompile(str(dll))
    assert not managed.exists()
    assert all(d.is_dir() for d in unrelated)


def test_failed_eviction_keeps_bytes_counted(tmp_path, monkeypatch):
    # The locked snapshot fails to delete; its bytes stay counted, so eviction
    # must still remove the next-oldest managed snapshot to honor the cap.
    root = tmp_path
    keep, locked, victim = root / "keep-0123456abcde-ilspy9", root / "A-locked-0123456abcde-ilspy0", \
        root / "B-old-0123456abcde-ilspy0"
    for d, mtime in ((locked, 1_000_000), (victim, 2_000_000)):
        d.mkdir()
        (d / "x.cs").write_text("x" * 500)
        os.utime(d, (mtime, mtime))
    keep.mkdir()
    (keep / "k.cs").write_text("x" * 100)
    real_rmtree = shutil.rmtree

    def failing_rmtree(p, **kw):
        if Path(p).name == locked.name:
            raise OSError("locked")
        real_rmtree(p, **kw)

    monkeypatch.setattr(D.shutil, "rmtree", failing_rmtree)
    monkeypatch.setenv("FASTSEARCH_DECOMPILE_MAX_BYTES", "300")
    D._enforce_cache_limit(root, keep=keep)
    assert locked.is_dir()
    assert not victim.exists()


def test_cache_limit_evicts_oldest_snapshots(fake, monkeypatch):
    dll, _ = fake
    root = D.snapshot_root()
    root.mkdir(parents=True, exist_ok=True)
    old1, old2 = root / "OldA-dead-0123456abcde-ilspy0", root / "OldB-dead-0123456abcde-ilspy0"
    for d, mtime in ((old1, 1_000_000), (old2, 2_000_000)):
        d.mkdir()
        (d / "x.cs").write_text("x" * 200)
        os.utime(d, (mtime, mtime))
    monkeypatch.setenv("FASTSEARCH_DECOMPILE_MAX_BYTES", "300")
    out = D.decompile(str(dll))
    assert not old1.exists()      # oldest evicted
    assert old2.exists()           # fits the cap once the oldest is gone
    assert str(root) in out        # the fresh snapshot is always kept


def test_kill_takes_down_process_tree_on_windows(monkeypatch):
    from fastsearch_mcp import search as S
    calls = []

    class Proc:
        pid = 4242

        def kill(self):
            calls.append("kill")

    monkeypatch.setattr(S, "IS_WINDOWS", True)
    monkeypatch.setattr(S.subprocess, "run", lambda a, **k: calls.append(a))
    S._kill(Proc())
    # taskkill /T resolves the tree through the still-alive parent, so it must run first
    assert calls[0][:4] == ["taskkill", "/F", "/T", "/PID"] and calls[0][4] == "4242"
    assert calls[1] == "kill"


def test_kill_falls_back_when_taskkill_fails(monkeypatch):
    from fastsearch_mcp import search as S
    killed = []

    class Proc:
        pid = 4242

        def kill(self):
            killed.append(True)

    def boom(args, timeout=5.0, **k):
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(S, "IS_WINDOWS", True)
    monkeypatch.setattr(S.subprocess, "run", boom)
    S._kill(Proc())  # must not raise
    assert killed == [True]
