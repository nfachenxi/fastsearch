"""Entry point: `fastsearch-mcp` — local stdio MCP server plus maintenance subcommands.

Only local operation is supported: the server always speaks MCP over stdio
(what Claude Desktop, Codex, Cursor and friends launch directly). There is no
HTTP/SSE network mode.
"""


import argparse
import subprocess
import sys


def _describe(path: str) -> tuple[bool, str]:
    """(ok, first line of `<tool> --version`); ok=False on startup error, timeout or empty output."""
    from .binaries import run_tool_version
    try:
        ver = run_tool_version(path)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"version check failed: {e}"
    return bool(ver), (ver.splitlines()[0] if ver else "(no --version output)")


def _doctor() -> int:
    """Report which fd/rg (and optionally ilspycmd / java decompilers) will be used,
    plus key settings. Never downloads: optional tools are only located, not fetched."""
    from .binaries import TOOLS, BinaryNotFound, cache_dir, find_existing
    from .decompile import max_cache_bytes, snapshot_root
    from .search import default_timeout

    print(f"cache dir: {cache_dir()}")
    ok = True
    for name, spec in TOOLS.items():
        try:
            path = find_existing(spec)
        except BinaryNotFound as e:
            ok = False
            print(f"{name}: NOT AVAILABLE\n  {e}")
            continue
        if path is None:
            ok = False
            print(f"{name}: not found; run with --install to download the pinned copy")
            continue
        ok_ver, desc = _describe(path)
        if ok_ver:
            print(f"{name}: {path}  ({desc})")
        else:
            ok = False
            print(f"{name}: UNUSABLE at {path}\n  {desc}")

    try:
        from .decompile import find_ilspycmd
        exe = find_ilspycmd()
        ok_ver, desc = _describe(exe)
        print(f"ilspycmd: {exe}  ({desc})" if ok_ver
              else f"ilspycmd: optional, unusable at {exe}  ({desc})")
    except Exception as e:  # optional tool, only used by the decompile tool
        print(f"ilspycmd: optional, not available ({e})")

    try:  # optional; the java_decompile tool degrades gracefully when missing
        from .java_decompile import BACKENDS, find_java, java_major, locate_backend
        try:
            java = find_java()
            print(f"java: {java}  (major {java_major(java)})")
        except Exception as e:
            print(f"java: optional, not available ({e})")
        for tool in BACKENDS:
            found = locate_backend(tool)  # env / bundled / cache only; no download here
            if found:
                print(f"{tool.name}: {found}")
            else:
                print(f"{tool.name}: optional, not available "
                      f"(set {tool.env}, install the bundled jar, or allow download)")
    except Exception as e:
        print(f"java decompilers: optional, not available ({e})")

    print(f"settings: timeout={default_timeout()}s, "
          f"decompile cache {snapshot_root()} (cap {max_cache_bytes()} bytes)")
    return 0 if ok else 1


def _install() -> int:
    """Make sure fd/rg are usable locally, downloading pinned copies if needed."""
    from .binaries import BinaryNotFound, cache_dir, get_binary

    print(f"cache dir: {cache_dir()}")
    ok = True
    for name in ("fd", "rg"):
        try:
            path = get_binary(name, log=lambda m: print(m, file=sys.stderr))
        except BinaryNotFound as e:
            ok = False
            print(f"{name}: NOT AVAILABLE\n  {e}")
            continue
        ok_ver, desc = _describe(path)
        if ok_ver:
            print(f"{name}: {path}  ({desc})")
        else:
            ok = False
            print(f"{name}: UNUSABLE at {path}\n  {desc}")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(
        prog="fastsearch-mcp",
        description="fd + ripgrep MCP server; runs locally over stdio",
    )
    ap.add_argument("--install", action="store_true",
                    help="verify/prepare local fd/rg (download the pinned copy if missing) and exit")
    ap.add_argument("--doctor", action="store_true",
                    help="check fd/rg and optional ilspycmd availability, versions and key settings, then exit")
    a = ap.parse_args(argv)

    if a.install:
        sys.exit(_install())
    if a.doctor:
        sys.exit(_doctor())

    from .server import mcp
    mcp.run()  # local stdio only


if __name__ == "__main__":
    main()
