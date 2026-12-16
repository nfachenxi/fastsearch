"""java_decompile: snapshot per artifact hash + decompiler version, Vineflower->CFR fallback,
single-class staging and failure cleanup. Uses a fake java/jar pair; the real smoke test is
skipped unless bundled jars, a Java runtime and some .jar on this machine exist."""
import glob
import hashlib
import os
import shutil
import sys
import time
import zipfile
from pathlib import Path

import pytest

from fastsearch_mcp import binaries as B, java_decompile as J, search as S

FAKE = r'''
import os, sys, time
args = sys.argv[1:]
mode = os.environ.get("FAKE_JAVA_MODE", "")
log = os.environ.get("FAKE_JAVA_LOG")
if log:
    with open(log, "a") as fh:
        fh.write(" ".join(args) + "\n")
pidfile = os.environ.get("FAKE_JAVA_PID_FILE")
if pidfile and mode == "hang":  # only these can outlive the killed .cmd wrapper
    with open(pidfile, "a") as fh:
        fh.write(str(os.getpid()) + "\n")
if args == ["-version"]:
    print('openjdk version "21.0.1" 2026-01-01')
    sys.exit(0)
jar = args[args.index("-jar") + 1] if "-jar" in args else ""
kind = os.path.basename(jar)
if "--help" in args:
    print("=== Vineflower Decompiler %s ===" % os.environ.get("FAKE_VF_VERSION", "9.9.9"))
    sys.exit(0)
if len(args) == 2 and kind == "cfr.jar":
    print("CFR %s" % os.environ.get("FAKE_CFR_VERSION", "8.8.8"))
    sys.exit(1)
if log and "--folder" in args:
    src = args[-2]
    if os.path.isdir(src):
        with open(log, "a") as fh:
            fh.write("DIR|" + src + "|" + ",".join(sorted(os.listdir(src))) + "\n")
if mode == "verbose":
    for i in range(5000):
        print("filler line %d" % i)
if mode == "hang":
    while True:
        time.sleep(1)
out = args[args.index("--outputdir") + 1] if "--outputdir" in args else args[-1]
if mode == "fail" or (mode == "vineflower-fail" and kind == "vineflower.jar"):
    open(os.path.join(out, "partial.java"), "w").close()
    sys.exit(3)
files = {
    "com/example/PlayerController.java": "public class PlayerController {}\n",
    "Ns/Other.java": "class Other {}\n",
    "Dup.java": "class Dup {}\n",
    "Sub/Dup.java": "class Dup {}\n",
}
for name, text in files.items():
    full = os.path.join(out, name)
    if os.path.dirname(full) != out:
        os.makedirs(os.path.dirname(full))
    with open(full, "w") as fh:
        fh.write(text)
if kind == "cfr.jar":
    with open(os.path.join(out, "summary.txt"), "w") as fh:
        fh.write("summary\n")
'''


def write_java(bin_dir, name="java.cmd"):
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "fake_java.py"
    script.write_text(FAKE)
    cmd = bin_dir / name
    # -version, --help and the decompile run all go through the stub.
    cmd.write_text(f'@"{sys.executable}" "{script}" %*\r\n@exit /b %errorlevel%\r\n')
    return cmd


@pytest.fixture()
def fake(tmp_path, monkeypatch):
    jars = tmp_path / "jars"
    jars.mkdir()
    vf, cfr = jars / "vineflower.jar", jars / "cfr.jar"
    vf.write_bytes(b"vineflower")
    cfr.write_bytes(b"cfr")
    monkeypatch.setenv(J.VINEFLOWER.env, str(vf))
    monkeypatch.setenv(J.CFR.env, str(cfr))
    monkeypatch.setenv(J.JAVA_ENV, str(write_java(tmp_path / "bin")))
    log = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_JAVA_LOG", str(log))
    pidfile = tmp_path / "pids.log"
    monkeypatch.setenv("FAKE_JAVA_PID_FILE", str(pidfile))
    artifact = tmp_path / "game.jar"
    artifact.write_bytes(b"v1")
    yield artifact, (lambda: log.read_text().splitlines() if log.exists() else [])
    # On Windows a timeout kills the .cmd wrapper's tree; kill recorded stubs as a backstop.
    if pidfile.exists():
        for pid in pidfile.read_text().split():
            try:
                os.kill(int(pid), 9)
            except (OSError, ValueError):
                pass


def decompiles(calls):
    return [c for c in calls if "--folder" in c or "--outputdir" in c]


def test_export_once_then_cached(fake):
    jar, calls = fake
    first = J.decompile(str(jar), "PlayerController")
    assert "exported in" in first and "public class PlayerController" in first
    assert "vineflower 9.9.9" in first and "-vineflower9.9.9" in first
    assert "--folder" in decompiles(calls())[0]
    second = J.decompile(str(jar), "PlayerController")
    assert "cached" in second and "public class PlayerController" in second
    assert len(decompiles(calls())) == 1


def test_new_artifact_version_gets_new_snapshot(fake):
    jar, calls = fake
    a = J.decompile(str(jar)).splitlines()[1]
    jar.write_bytes(b"v2")
    b = J.decompile(str(jar)).splitlines()[1]
    assert a != b and len(decompiles(calls())) == 2
    assert len(list(J.snapshot_root().iterdir())) == 2


def test_new_decompiler_version_gets_new_snapshot(fake, tmp_path, monkeypatch):
    jar, calls = fake
    J.decompile(str(jar))
    # a new java path also invalidates the cached version lookup
    monkeypatch.setenv(J.JAVA_ENV, str(write_java(tmp_path / "bin2")))
    monkeypatch.setenv("FAKE_VF_VERSION", "7.7.7")
    out = J.decompile(str(jar))
    assert "exported in" in out and "-vineflower7.7.7" in out and len(decompiles(calls())) == 2


def test_vineflower_failure_falls_back_to_cfr(fake, monkeypatch):
    jar, calls = fake
    monkeypatch.setenv("FAKE_JAVA_MODE", "vineflower-fail")
    out = J.decompile(str(jar), "PlayerController")
    assert "cfr 8.8.8" in out and "public class PlayerController" in out
    assert len(decompiles(calls())) == 2
    snaps = list(J.snapshot_root().iterdir())
    assert len(snaps) == 1 and not (snaps[0] / "summary.txt").exists()


def test_both_backends_fail(fake, monkeypatch):
    jar, _ = fake
    monkeypatch.setenv("FAKE_JAVA_MODE", "fail")
    with pytest.raises(S.SearchError) as e:
        J.decompile(str(jar))
    assert e.value.code == "decompile_failed"
    assert "vineflower" in str(e.value) and "cfr" in str(e.value)
    assert list(J.snapshot_root().iterdir()) == []


def test_timeout_leaves_nothing(fake, monkeypatch):
    jar, _ = fake
    monkeypatch.setenv("FAKE_JAVA_MODE", "hang")
    monkeypatch.setattr(J, "EXPORT_TIMEOUT", 0.5)
    started = time.perf_counter()
    with pytest.raises(S.SearchError) as e:
        J.decompile(str(jar))
    assert time.perf_counter() - started < 5
    assert e.value.code == "decompile_timeout"
    assert list(J.snapshot_root().iterdir()) == []
    # the .cmd wrapper's python child must not outlive the tree kill
    pids = Path(os.environ["FAKE_JAVA_PID_FILE"])
    if sys.platform == "win32" and pids.exists():
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        for pid in pids.read_text().split():
            alive = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if alive:
                k32.CloseHandle(alive)
                raise AssertionError(f"orphan stub process survived the tree kill: {pid}")


def test_snapshot_listing_and_type_lookup(fake):
    jar, _ = fake
    out = J.decompile(str(jar))
    assert "4 .java files" in out and "search_text" in out
    assert "public class PlayerController" in J.decompile(str(jar), "com.example.PlayerController")
    assert "class Other" in J.decompile(str(jar), "Ns.Other")
    assert "2 files named Dup.java" in J.decompile(str(jar), "Dup")
    assert "No file named Missing.java" in J.decompile(str(jar), "Missing")


def test_single_class_stages_outer_and_nested(fake, tmp_path, monkeypatch):
    jar, calls = fake
    classes = tmp_path / "classes"
    classes.mkdir()
    for name in ("Foo.class", "Foo$Inner.class", "FooBar.class", "Bar.class"):
        (classes / name).write_bytes(b"class")
    monkeypatch.setenv("FAKE_JAVA_MODE", "fail")
    with pytest.raises(S.SearchError):
        J.decompile(str(classes / "Foo$Inner.class"))
    listing = next(c for c in calls() if c.startswith("DIR|"))
    _, staged, names = listing.split("|")
    assert names == "Foo$Inner.class,Foo.class" and "FooBar.class" not in names
    assert not os.path.exists(staged)  # staging removed afterwards


def test_bad_inputs(fake, tmp_path, monkeypatch):
    jar, _ = fake
    txt = tmp_path / "a.txt"
    txt.write_text("x")
    with pytest.raises(S.SearchError) as e:
        J.decompile(str(txt))
    assert e.value.code == "not_java"
    monkeypatch.setenv(J.JAVA_ENV, str(tmp_path / "missing.exe"))
    with pytest.raises(S.SearchError) as e:
        J.decompile(str(jar))
    assert e.value.code == "java_missing"


def test_missing_backends(tmp_path, monkeypatch):
    monkeypatch.setenv(J.JAVA_ENV, str(write_java(tmp_path / "bin")))
    monkeypatch.setenv("FASTSEARCH_NO_DOWNLOAD", "1")
    monkeypatch.setenv("FASTSEARCH_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv(J.VINEFLOWER.env, raising=False)
    monkeypatch.delenv(J.CFR.env, raising=False)
    monkeypatch.setattr(J, "BACKENDS", (
        J.Backend(**{**J.VINEFLOWER.__dict__, "bundled": tmp_path / "none-vf.jar"}),
        J.Backend(**{**J.CFR.__dict__, "bundled": tmp_path / "none-cfr.jar"}),
    ))
    jar = tmp_path / "a.jar"
    jar.write_bytes(b"x")
    with pytest.raises(S.SearchError) as e:
        J.decompile(str(jar))
    assert e.value.code == "decompiler_missing"


# ---------------------------------------------------------------- cache budget & downloads

def test_java_snapshots_share_the_cache_budget(fake, monkeypatch):
    from fastsearch_mcp.decompile import _is_managed_snapshot

    jar, _ = fake
    J.decompile(str(jar))  # snapshot A (java, -vineflower...)
    root = J.snapshot_root()
    snap_a = next(p for p in root.iterdir() if _is_managed_snapshot(p))
    unrelated = root / "unrelated-dir"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("keep")
    net_snap = root / "Old-0123456abcde-ilspy1.2.3"  # a .NET-style managed snapshot
    net_snap.mkdir()
    (net_snap / "a.cs").write_text("x")

    monkeypatch.setenv("FASTSEARCH_DECOMPILE_MAX_BYTES", "1")  # evict every other snapshot
    jar.write_bytes(b"v2")
    second = J.decompile(str(jar))  # snapshot B kept; A and the .NET snapshot evicted
    assert "exported in" in second
    snap_b = next(p for p in root.iterdir() if _is_managed_snapshot(p))
    assert snap_b != snap_a and not snap_a.exists() and not net_snap.exists()
    assert (unrelated / "keep.txt").exists()  # never touches dirs it did not export


def test_manifest_download_verifies_sha256_and_rejects_mismatch(tmp_path, monkeypatch):
    monkeypatch.setenv("FASTSEARCH_CACHE_DIR", str(tmp_path / "cache"))
    data = b"jar-bytes"
    entry = {"tool": "vineflower", "version": "1.12.0",
             "downloads": [{"url": "https://example.invalid/vf.jar",
                            "sha256": hashlib.sha256(data).hexdigest()}]}
    seen = {}
    monkeypatch.setattr(J, "manifest_tool", lambda name: entry)

    def fake_get(url, timeout=60):
        seen["url"] = url
        return data

    monkeypatch.setattr(B, "_http_get", fake_get)
    dest = J.download(J.VINEFLOWER)
    assert seen["url"] == "https://example.invalid/vf.jar"
    assert dest.read_bytes() == data
    assert dest == tmp_path / "cache" / "vineflower-1.12.0" / "vineflower.jar"
    assert list((tmp_path / "cache").rglob("*.tmp")) == []  # no temp files left behind

    entry["downloads"][0]["sha256"] = "0" * 64  # corrupt the pin
    with pytest.raises(S.SearchError) as e:
        J.download(J.VINEFLOWER)
    assert e.value.code == "decompiler_missing" and "sha256 mismatch" in str(e.value)
    assert list((tmp_path / "cache").rglob("*.tmp")) == []


def test_manifest_download_uses_github_mirror(tmp_path, monkeypatch):
    monkeypatch.setenv("FASTSEARCH_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("FASTSEARCH_GITHUB_MIRROR", "https://mirror.example/gh/")
    data = b"jar-bytes"
    entry = {"tool": "vineflower", "version": "1.12.0",
             "downloads": [{"url": "https://github.com/Vineflower/vineflower/x.jar",
                            "sha256": hashlib.sha256(data).hexdigest()}]}
    monkeypatch.setattr(J, "manifest_tool", lambda name: entry)
    seen = {}
    def fake_get(url, timeout=60):
        seen["url"] = url
        return data

    monkeypatch.setattr(B, "_http_get", fake_get)
    J.download(J.VINEFLOWER)
    assert seen["url"] == "https://mirror.example/gh/https://github.com/Vineflower/vineflower/x.jar"


def test_manifest_entry_matches_bundled_pins():
    for tool in J.BACKENDS:
        entry = J.manifest_tool(tool.name)
        assert entry and entry["downloads"], tool.name
        assert entry["downloads"][0]["url"].startswith("https://")


def _sample_jar():
    roots = [os.path.expanduser("~/.gradle/caches/modules-2/files-2.1"),
             os.path.expanduser("~/.m2/repository")]
    found = []
    for root in roots:
        found += glob.glob(os.path.join(root, "**", "*.jar"), recursive=True)
    found = [f for f in found if os.path.getsize(f) < 2_000_000]
    for path in sorted(found, key=os.path.getsize):
        try:
            with zipfile.ZipFile(path) as zf:
                if any(n.endswith(".class") for n in zf.namelist()):
                    return path
        except (OSError, zipfile.BadZipFile):
            continue
    return None

def test_stale_tmp_uses_java_safe_threshold(fake):
    jar, _ = fake
    root = J.snapshot_root()
    root.mkdir(parents=True, exist_ok=True)
    active = root / (J.TMP_PREFIX + "java" + ".tmp")
    stale = root / (J.TMP_PREFIX + "crashed" + ".tmp")
    for d in (active, stale):
        d.mkdir()
    now = time.time()
    os.utime(active, (now - 400, now - 400))    # 400 s into a 600 s export: keep
    os.utime(stale, (now - 901, now - 901))     # past STALE_TMP_AGE: remove
    J._clean_stale_tmp(root)
    assert active.is_dir() and not stale.exists()


def test_nested_class_edit_invalidates_class_cache(fake, tmp_path):
    jar, calls = fake
    classes = tmp_path / "classes"
    classes.mkdir()
    (classes / "Foo.class").write_bytes(b"outer-v1")
    (classes / "Foo$Inner.class").write_bytes(b"inner-v1")
    J.decompile(str(classes / "Foo.class"))
    assert "cached" in J.decompile(str(classes / "Foo.class"))
    assert len(decompiles(calls())) == 1
    (classes / "Foo$Inner.class").write_bytes(b"inner-v2")
    out = J.decompile(str(classes / "Foo.class"))
    assert "exported in" in out and len(decompiles(calls())) == 2


def test_timeout_with_failing_kill_is_bounded(fake, monkeypatch):
    jar, _ = fake
    monkeypatch.setenv("FAKE_JAVA_MODE", "hang")
    monkeypatch.setattr(J, "EXPORT_TIMEOUT", 0.5)
    monkeypatch.setattr(S, "_kill", lambda proc: None)  # tree kill fails: wait must be bounded
    started = time.perf_counter()
    with pytest.raises(S.SearchError) as e:
        J.decompile(str(jar))
    assert time.perf_counter() - started < 30
    assert e.value.code == "decompile_timeout"


def test_run_reads_only_the_log_tail(fake, monkeypatch):
    jar, _ = fake
    monkeypatch.setenv("FAKE_JAVA_MODE", "verbose")
    code, tail = J._run([os.environ[J.JAVA_ENV], "-jar", str(jar), "--help"], 30)
    assert code == 0
    assert len(tail) <= 4000 and "Vineflower Decompiler" in tail
    assert "filler line 0\n" not in tail  # early output was dropped, not buffered whole

@pytest.mark.skipif(not (J.VINEFLOWER.bundled.is_file() and J.CFR.bundled.is_file()),
                    reason="run scripts/bundle.py fetch . first")
@pytest.mark.skipif(shutil.which("java") is None, reason="no Java runtime")
@pytest.mark.skipif(_sample_jar() is None, reason="no small .jar on this machine to decompile")
def test_bundled_decompilers_smoke(monkeypatch):
    monkeypatch.delenv(J.VINEFLOWER.env, raising=False)
    monkeypatch.delenv(J.CFR.env, raising=False)
    jar = _sample_jar()
    out = J.decompile(jar)
    assert "vineflower 1.12.0" in out and "search_text" in out
    assert "cached" in J.decompile(jar)
