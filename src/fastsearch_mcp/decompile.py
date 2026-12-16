"""Version-pinned decompile snapshots: one full ilspycmd export per DLL hash and decompiler version."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import search as S
from .binaries import EXE, cache_dir, run_tool_version

EXPORT_TIMEOUT = 300  # full export of a ~5 MB game assembly measured at 1.7 s (ilspycmd 11.2); one past call hung 3.2 h
DEFAULT_MAX_CACHE_BYTES = 1 << 30  # 1 GiB of decompiled snapshots before old ones are evicted
STALE_TMP_AGE = 900  # strictly above both EXPORT_TIMEOUT (300) and java_decompile.EXPORT_TIMEOUT (600)
PATH_ENV = "FASTSEARCH_ILSPYCMD_PATH"
TMP_PREFIX = ".fastsearch-tmp-"  # our export temp dirs; only these are ever cleaned up
BUNDLED = Path(__file__).parent / "bin" / "ilspycmd" / ("ilspycmd" + EXE)
_versions: dict[tuple[str, float], str] = {}


def snapshot_root() -> Path:
    """Root for .NET and Java decompile snapshots (FASTSEARCH_DECOMPILE_DIR overrides)."""
    return Path(os.environ.get("FASTSEARCH_DECOMPILE_DIR") or cache_dir().parent / "decompile")


def max_cache_bytes() -> int:
    """Total snapshot budget; FASTSEARCH_DECOMPILE_MAX_BYTES accepts plain bytes or K/M/G suffixes."""
    raw = os.environ.get("FASTSEARCH_DECOMPILE_MAX_BYTES", "").strip()
    total = DEFAULT_MAX_CACHE_BYTES
    if raw:
        m = re.match(r"^(\d+(?:\.\d+)?)\s*([KMG]?)B?$", raw, re.I)
        if m:
            mult = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30}[m.group(2).upper()]
            total = int(float(m.group(1)) * mult)
        else:
            try:
                total = int(raw)
            except ValueError:
                pass
    return max(0, total)


def find_ilspycmd() -> str:
    """Explicit env var, then the copy bundled with the package, then PATH."""
    explicit = os.environ.get(PATH_ENV)
    if explicit:
        if os.path.isfile(explicit):
            return explicit
        raise S.SearchError(f"{PATH_ENV}={explicit} does not exist", "ilspycmd_missing")
    if BUNDLED.is_file():
        return str(BUNDLED)
    found = shutil.which("ilspycmd")
    if found:
        return found
    raise S.SearchError("ilspycmd not found: no bundled copy and none on PATH. "
                        "Install: dotnet tool install -g ilspycmd", "ilspycmd_missing")


def decompiler_version(exe: str) -> str:
    """`ilspycmd --version`, cached per binary; part of the snapshot name because
    different decompiler versions render the same DLL differently."""
    key = (exe, os.path.getmtime(exe))
    if key not in _versions:
        try:
            out = run_tool_version(exe, timeout=10)
        except (OSError, subprocess.SubprocessError) as e:
            raise S.SearchError(f"ilspycmd --version failed: {e}", "decompile_failed") from e
        m = re.search(r"ilspycmd:\s*([\w.]+)", out) or re.search(r"(\d+(?:\.\d+)+)", out)
        _versions[key] = m.group(1) if m else "unknown"
    return _versions[key]


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_managed_snapshot(p: Path) -> bool:
    """True only for snapshot dirs exported by this package, matching the exact
    name format `<stem>-<12 hex sha>-<ilspy|vineflower|cfr><version>`; plain
    directories like `notes-cfr-backup` never qualify."""
    return p.is_dir() and _SNAPSHOT_RE.match(p.name) is not None


_SNAPSHOT_RE = re.compile(r"^.+-[0-9a-f]{12}-(?:ilspy|vineflower|cfr).+$")


def _clean_stale_tmp(root: Path, max_age: float = STALE_TMP_AGE) -> None:
    """Remove only our own temp exports left behind by crashed runs, and only
    once idle past `max_age` (default safely above every module's export
    timeout) — never an export in progress, never anything we did not create."""
    if not root.is_dir():
        return
    for p in root.iterdir():
        if not (p.is_dir() and p.name.startswith(TMP_PREFIX) and p.name.endswith(".tmp")):
            continue
        try:
            if time.time() - p.stat().st_mtime > max_age:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def _dir_size(path: Path) -> int:
    total = 0
    for f in path.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:  # entry vanished concurrently
            continue
    return total


def _enforce_cache_limit(root: Path, keep: Path) -> None:
    """Evict oldest managed snapshots (by mtime) until the total fits the budget;
    never touches `keep`, temp dirs, or anything this module did not export."""
    cap = max_cache_bytes()
    if cap <= 0:
        return
    try:
        snaps = [p for p in root.iterdir() if p != keep and _is_managed_snapshot(p)]
    except OSError:
        return

    def _mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    total = _dir_size(keep) + sum(_dir_size(p) for p in snaps)
    if total <= cap:
        return
    for p in sorted(snaps, key=_mtime):
        if total <= cap:
            break
        size = _dir_size(p)
        try:
            shutil.rmtree(p)
        except OSError:  # failed eviction keeps its bytes counted in the budget
            continue
        total -= size


def decompile(dll: str, type_name: str | None = None) -> str:
    path = S.normalize_path(dll)
    if not (os.path.isfile(path) and path.lower().endswith(".dll")):
        raise S.SearchError(f"Not a .dll file: {path}", "not_dll")
    exe = find_ilspycmd()
    version = decompiler_version(exe)

    digest = _sha256(path)[:12]
    snap = snapshot_root() / f"{Path(path).stem}-{digest}-ilspy{version}"
    cached = snap.is_dir()
    note = "cached"
    if not cached:
        snap.parent.mkdir(parents=True, exist_ok=True)
        _clean_stale_tmp(snap.parent)
        tmp = tempfile.mkdtemp(prefix=TMP_PREFIX, suffix=".tmp", dir=snap.parent)
        started = time.perf_counter()
        try:
            res = S.run_streaming([exe, "-p", "-o", tmp, path], lambda _: True, timeout=EXPORT_TIMEOUT)
            if res.timed_out:
                raise S.SearchError(f"ilspycmd timed out after {EXPORT_TIMEOUT}s on {path}", "decompile_timeout")
            if res.returncode != 0:
                raise S.SearchError(f"ilspycmd failed (exit {res.returncode}) on {path}{S._stderr_hint(res)}",
                                    "decompile_failed")
            try:
                os.replace(tmp, snap)
            except OSError:
                if not snap.is_dir():  # otherwise a concurrent call published the same snapshot first
                    raise
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        _enforce_cache_limit(snap.parent, keep=snap)
        note = f"exported in {time.perf_counter() - started:.1f}s"

    files = sorted(snap.rglob("*.cs"))
    head = f"{path}\nsnapshot: {snap}  [sha256 {digest}, ilspycmd {version}, {note}, {len(files)} .cs files]"
    if not type_name:
        return head + f"\nSearch it with search_text(path=\"{snap}\") and read files with read_lines."

    name = type_name.rsplit(".", 1)[-1]
    hits = [f for f in files if f.stem == name]
    if len(hits) == 1:
        return head + "\n" + S.read_lines(str(hits[0]))
    if hits:
        return head + f"\n{len(hits)} files named {name}.cs:\n" + "\n".join(str(f) for f in hits)
    return (head + f"\nNo file named {name}.cs (nested or generic types live inside another file). "
            f"Try search_text(pattern=\"class {name}\\b\", path=\"{snap}\").")
