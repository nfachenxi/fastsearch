"""Version-pinned Java decompile snapshots: Vineflower with CFR fallback.

One full export per artifact hash and decompiler version, mirroring decompile.py
for .NET. The Java runtime is discovered on this machine (never bundled); jar
download URLs and SHA256 come from bundled-binaries.json (single source of
truth), reusing the binaries.py downloader and the decompile.py cache budget.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import binaries as B
from . import search as S
from .binaries import CREATE_NO_WINDOW, IS_WINDOWS, cache_dir, manifest_tool
from .decompile import TMP_PREFIX, _clean_stale_tmp, _enforce_cache_limit, snapshot_root

EXPORT_TIMEOUT = 600  # large application jars can take minutes; measured 3.4 s for a 283 KB jar
VERSION_TIMEOUT = 60
JAVA_ENV = "FASTSEARCH_JAVA_PATH"


@dataclass(frozen=True)
class Backend:
    name: str
    env: str
    bundled: Path
    java_major: int          # minimum runtime for this decompiler
    version_re: str


VINEFLOWER = Backend(
    name="vineflower",
    env="FASTSEARCH_VINEFLOWER_PATH",
    bundled=Path(__file__).parent / "bin" / "vineflower" / "vineflower.jar",
    java_major=17,           # 1.12.0 requires Java 17+
    version_re=r"Vineflower Decompiler\s+(\S+)",
)
CFR = Backend(
    name="cfr",
    env="FASTSEARCH_CFR_PATH",
    bundled=Path(__file__).parent / "bin" / "cfr" / "cfr.jar",
    java_major=8,
    version_re=r"CFR\s+(\d+(?:\.\d+)+)",
)
BACKENDS = (VINEFLOWER, CFR)

_versions: dict[tuple[str, str, float], str] = {}
_java_majors: dict[tuple[str, float], int] = {}


def find_java() -> str:
    """Explicit env var, then JAVA_HOME, then PATH."""
    explicit = os.environ.get(JAVA_ENV)
    if explicit:
        if os.path.isfile(explicit):
            return explicit
        raise S.SearchError(f"{JAVA_ENV}={explicit} does not exist", "java_missing")
    home = os.environ.get("JAVA_HOME")
    if home:
        exe = "java.exe" if IS_WINDOWS else "java"
        candidate = Path(home) / "bin" / exe
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("java")
    if found:
        return found
    raise S.SearchError(
        "Java runtime not found. Install Java 17+ (CFR alone needs 8+), set JAVA_HOME, "
        "or set FASTSEARCH_JAVA_PATH.", "java_missing")


def _run_capture(cmd: list[str], timeout: float, code: str) -> str:
    """Combined stdout+stderr. A timeout kills the whole process tree — java.cmd
    wrappers spawn children that survive the death of the wrapper alone."""
    kw: dict[str, Any] = {}
    if IS_WINDOWS:
        kw["creationflags"] = CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, **kw)
    except OSError as e:
        raise S.SearchError(f"Failed to start {cmd[0]}: {e}", "java_missing") from e
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        S._kill(proc)
        try:
            out, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out = ""
        raise S.SearchError(f"{Path(cmd[-1]).stem} timed out after {timeout:g}s", code)
    return out or ""


def java_major(java: str) -> int:
    """Major version of the runtime, or 0 when it cannot be parsed."""
    key = (java, os.path.getmtime(java))
    if key not in _java_majors:
        out = _run_capture([java, "-version"], VERSION_TIMEOUT, "java_missing")
        m = re.search(r'version "(\d+)(?:\.(\d+))?', out)
        major = int(m.group(1)) if m else 0
        if major == 1 and m and m.group(2):  # Java 8 reports 1.8.0_x
            major = int(m.group(2))
        _java_majors[key] = major
    return _java_majors[key]


def locate_backend(tool: Backend) -> str | None:
    """Explicit env var, then the bundled jar, then the download cache; never downloads."""
    explicit = os.environ.get(tool.env)
    if explicit:
        return explicit if os.path.isfile(explicit) else None
    if tool.bundled.is_file():
        return str(tool.bundled)
    entry = manifest_tool(tool.name)
    if entry and entry.get("version"):
        cached = cache_dir() / f"{tool.name}-{entry['version']}" / f"{tool.name}.jar"
        if cached.is_file():
            return str(cached)
    return None


def find_backend(tool: Backend) -> str:
    """Explicit env var, then the bundled jar, then the download cache, then download."""
    found = locate_backend(tool)
    if found:
        return found
    explicit = os.environ.get(tool.env)
    if explicit:
        raise S.SearchError(f"{tool.env}={explicit} does not exist", "decompiler_missing")
    if os.environ.get("FASTSEARCH_NO_DOWNLOAD") == "1":
        raise S.SearchError(
            f"{tool.name} not found and auto-download is disabled (FASTSEARCH_NO_DOWNLOAD=1).",
            "decompiler_missing")
    return str(download(tool))


def download(tool: Backend) -> Path:
    """Fetch the jar pinned in bundled-binaries.json, verify its SHA256 and publish
    it atomically; honors FASTSEARCH_GITHUB_MIRROR / HTTPS_PROXY via binaries."""
    entry = manifest_tool(tool.name)
    if not entry or not entry.get("downloads") or not entry.get("version"):
        raise S.SearchError(f"No bundled-binaries.json entry for {tool.name}", "decompiler_missing")
    dl = entry["downloads"][0]
    url, sha = dl["url"], dl["sha256"]
    if "github.com" in url:  # GitHub assets only; Maven Central is reachable directly
        mirror = os.environ.get("FASTSEARCH_GITHUB_MIRROR", "").strip()
        if mirror:
            url = mirror.rstrip("/") + "/" + url
    try:
        data = B._http_get(url, timeout=300)
    except Exception as e:
        raise S.SearchError(f"Could not download {tool.name} from {url}: {e}",
                            "decompiler_missing") from e
    got = hashlib.sha256(data).hexdigest()
    if got != sha:
        raise S.SearchError(f"sha256 mismatch for {tool.name}: expected {sha}, got {got}",
                            "decompiler_missing")
    dest = cache_dir() / f"{tool.name}-{entry['version']}" / f"{tool.name}.jar"
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=dest.name + ".", suffix=".tmp", dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return dest


def backend_version(java: str, jar: str, tool: Backend) -> str:
    """`--help` / no-arg output of the jar, cached per java + jar; part of the snapshot name
    because different decompiler versions render the same class differently."""
    key = (java, jar, os.path.getmtime(jar))
    if key not in _versions:
        cmd = [java, "-jar", jar, "--help"] if tool.name == "vineflower" else [java, "-jar", jar]
        out = _run_capture(cmd, VERSION_TIMEOUT, "decompile_failed")
        m = re.search(tool.version_re, out)
        _versions[key] = m.group(1) if m else "unknown"
    return _versions[key]


def _sha12(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()[:12]


def _sha12_family(files: list[Path]) -> str:
    """Joint hash of a .class family: file names and contents, sorted by name,
    so editing any nested class (`Foo$Inner.class`) invalidates the cache."""
    digest = hashlib.sha256()
    for f in sorted(files, key=lambda p: p.name):
        digest.update(f.name.encode("utf-8", "surrogateescape") + b"\0")
        with open(f, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()[:12]


def _run(cmd: list[str], timeout: float) -> tuple[int, str]:
    """Run to completion with output in a temp file (decompilers log one line per class).
    A timeout kills the whole process tree, not just the java.cmd wrapper."""
    with tempfile.TemporaryFile() as log:
        kw: dict[str, Any] = {}
        if IS_WINDOWS:
            kw["creationflags"] = CREATE_NO_WINDOW
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=subprocess.STDOUT, **kw)
        except OSError as e:
            raise S.SearchError(f"Failed to start {cmd[0]}: {e}", "java_missing") from e
        timed_out = False
        code = -1
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            S._kill(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass  # grandchildren may still hold the log pipe; never hang the caller
        log.seek(0, os.SEEK_END)
        log.seek(max(0, log.tell() - 16384))  # read only the tail, not the whole log
        tail = log.read().decode("utf-8", "replace")[-4000:].strip()

    if timed_out:
        hint = f"\n[decompiler output]\n{tail}" if tail else ""
        raise S.SearchError(f"{Path(cmd[2]).stem} timed out after {timeout:g}s{hint}",
                            "decompile_timeout")
    return code, tail


def _class_family(path: str) -> tuple[Path, Path, list[Path]]:
    """Outer class file and its nested classes (`Foo.class`, `Foo$*.class`)."""
    p = Path(path)
    outer = p.stem.split("$", 1)[0]
    family = [f for f in p.parent.iterdir()
              if f.is_file() and f.suffix.lower() == ".class"
              and (f.stem == outer or f.stem.startswith(outer + "$"))]
    return p, p.parent, family


def _export(java: str, jar: str, tool: Backend, path: str, out: str) -> None:
    staging: str | None = None
    try:
        source = path
        external: list[str] = []
        if path.lower().endswith(".class"):
            # Both decompilers prefer a directory/outer class with its nested classes present.
            class_file, parent, family = _class_family(path)
            staging = tempfile.mkdtemp(prefix="fastsearch-class-")
            for f in family:
                shutil.copy2(f, staging)
            outer = Path(staging) / (class_file.stem.split("$", 1)[0] + ".class")
            source = str(outer) if tool.name == "cfr" else staging
            external = [f"--add-external={parent}"]

        if tool.name == "vineflower":
            cmd = [java, "-jar", jar, "-s", "--folder", *external, source, out]
        else:
            cmd = [java, "-jar", jar, source, "--outputdir", out, "--silent", "true"]
        code, tail = _run(cmd, EXPORT_TIMEOUT)

        if tool.name == "cfr":
            summary = Path(out) / "summary.txt"
            if summary.is_file():
                summary.unlink()
        files = list(Path(out).rglob("*.java"))
        if code != 0 or not files:
            hint = f"\n[decompiler output]\n{tail}" if tail else ""
            raise S.SearchError(
                f"{tool.name} failed (exit {code}, {len(files)} .java files) on {path}{hint}",
                "decompile_failed")
    finally:
        if staging:
            shutil.rmtree(staging, ignore_errors=True)


def _type_source(files: list[Path], snap: Path, type_name: str) -> str:
    name = type_name.strip().strip('"').strip("'")
    if name.lower().endswith(".java"):
        name = name[:-5]
    name = name.replace("/", ".").replace("\\", ".")
    simple = name.rsplit(".", 1)[-1].split("$", 1)[0]
    if "." in name:
        wanted = name.replace(".", "/") + ".java"
        exact = [f for f in files if f.relative_to(snap).as_posix().endswith(wanted)]
        if len(exact) == 1:
            return S.read_lines(str(exact[0]))
    hits = [f for f in files if f.stem == simple]
    if len(hits) == 1:
        return S.read_lines(str(hits[0]))
    if hits:
        return f"{len(hits)} files named {simple}.java:\n" + "\n".join(str(f) for f in hits)
    return (f"No file named {simple}.java (nested classes live inside their outer class file). "
            f'Try search_text(pattern="class {simple}\\b", path="{snap}").')


def decompile(path: str, type_name: str | None = None) -> str:
    path = S.normalize_path(path)
    if not (os.path.isfile(path) and path.lower().endswith((".jar", ".class"))):
        raise S.SearchError(f"Not a .jar or .class file: {path}", "not_java")

    java = find_java()
    major = java_major(java)
    if path.lower().endswith(".class"):
        _, _, family = _class_family(path)
        digest = _sha12_family(family)
    else:
        digest = _sha12(path)
    stem = Path(path).stem
    root = snapshot_root()

    available: list[tuple[Backend, str, str]] = []
    skipped: list[str] = []
    for tool in BACKENDS:
        if major and major < tool.java_major:
            skipped.append(f"{tool.name} needs Java {tool.java_major}+")
            continue
        try:
            jar = find_backend(tool)
            available.append((tool, jar, backend_version(java, jar, tool)))
        except S.SearchError as e:
            skipped.append(f"{tool.name}: {e}")
            continue
    if not available:
        raise S.SearchError(
            "No usable Java decompiler. " + "; ".join(skipped), "decompiler_missing")

    candidates = []
    for tool, jar, version in available:
        snap = root / f"{stem}-{digest}-{tool.name}{version}"
        candidates.append((tool, jar, version, snap))
        if snap.is_dir():
            return _respond(path, snap, digest, tool, version, "cached", type_name)

    root.mkdir(parents=True, exist_ok=True)
    _clean_stale_tmp(root)
    errors: list[str] = []
    timed_out = False
    for tool, jar, version, snap in candidates:
        tmp = tempfile.mkdtemp(prefix=TMP_PREFIX, suffix=".tmp", dir=root)
        started = time.perf_counter()
        try:
            _export(java, jar, tool, path, tmp)
            try:
                os.replace(tmp, snap)
            except OSError:
                if not snap.is_dir():  # otherwise a concurrent call published the same snapshot first
                    raise
        except S.SearchError as e:
            errors.append(f"{tool.name} {version}: {e}")
            timed_out = timed_out or e.code == "decompile_timeout"
            continue
        except OSError as e:  # staging/copy/unlink failures inside the snapshot
            errors.append(f"{tool.name} {version}: {e}")
            continue
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        _enforce_cache_limit(root, keep=snap)
        note = f"exported in {time.perf_counter() - started:.1f}s"
        return _respond(path, snap, digest, tool, version, note, type_name)

    raise S.SearchError(
        "Java decompilation failed. " + " | ".join(errors),
        "decompile_timeout" if timed_out else "decompile_failed")


def _respond(path: str, snap: Path, digest: str, tool: Backend, version: str,
             note: str, type_name: str | None) -> str:
    files = sorted(snap.rglob("*.java"))
    head = (f"{path}\nsnapshot: {snap}  [sha256 {digest}, {tool.name} {version}, "
            f"{note}, {len(files)} .java files]")
    if not type_name:
        return head + f'\nSearch it with search_text(path="{snap}") and read files with read_lines.'
    return head + "\n" + _type_source(files, snap, type_name)
