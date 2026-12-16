"""CLI entry point: local stdio only; --doctor / --install are timeout-safe."""
import subprocess
import sys

import pytest

from fastsearch_mcp import binaries as B
from fastsearch_mcp.__main__ import main


@pytest.mark.parametrize("bad", [
    ["--transport", "streamable-http"],
    ["--transport", "sse"],
    ["--host", "0.0.0.0"],
    ["--port", "8765"],
    ["report"],
    ["compare"],
])
def test_nonlocal_and_removed_modes_are_rejected(bad):
    with pytest.raises(SystemExit) as exc:
        main(bad)
    assert exc.value.code == 2


def test_help_lists_only_local_options(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--doctor" in out and "--install" in out
    assert "transport" not in out and "--host" not in out and "--port" not in out


def _fake_tools(tmp_path, monkeypatch):
    fd, rg = tmp_path / "fd.exe", tmp_path / "rg.exe"
    fd.write_bytes(b"")
    rg.write_bytes(b"")
    monkeypatch.setenv("FASTSEARCH_FD_PATH", str(fd))
    monkeypatch.setenv("FASTSEARCH_RG_PATH", str(rg))
    return fd, rg


def test_doctor_reports_tools_and_settings(tmp_path, monkeypatch, capsys):
    fd, rg = _fake_tools(tmp_path, monkeypatch)
    monkeypatch.delenv("FASTSEARCH_ILSPYCMD_PATH", raising=False)
    monkeypatch.setattr(B, "run_tool_version",
                        lambda p, timeout=5.0: "fd 10.5.2" if p == str(fd) else "ripgrep 15.2.0")
    with pytest.raises(SystemExit) as exc:
        main(["--doctor"])
    out = capsys.readouterr().out
    assert f"fd: {fd}" in out and "(fd 10.5.2)" in out
    assert "ilspycmd:" in out and "settings:" in out and "timeout=" in out


def test_doctor_fails_when_version_check_fails(tmp_path, monkeypatch, capsys):
    _fake_tools(tmp_path, monkeypatch)

    def boom(path, timeout=5.0):
        raise subprocess.TimeoutExpired([path], timeout)

    monkeypatch.setattr(B, "run_tool_version", boom)
    with pytest.raises(SystemExit) as exc:
        main(["--doctor"])
    assert exc.value.code == 1  # a required tool whose version check fails is a failure
    out = capsys.readouterr().out
    assert "UNUSABLE" in out and "version check failed" in out and "settings:" in out


def test_doctor_fails_on_nonexecutable_tool_path(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "README.md"  # exists, but not an executable
    bad.write_text("not an exe")
    monkeypatch.setenv("FASTSEARCH_FD_PATH", str(bad))
    monkeypatch.setenv("FASTSEARCH_RG_PATH", str(tmp_path / "rg.exe"))
    (tmp_path / "rg.exe").write_bytes(b"")
    monkeypatch.delenv("FASTSEARCH_ILSPYCMD_PATH", raising=False)
    monkeypatch.setattr(B, "run_tool_version",
                        lambda p, timeout=5.0: "" if str(bad) == p else "ripgrep 15.2.0")
    with pytest.raises(SystemExit) as exc:
        main(["--doctor"])
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert f"fd: UNUSABLE at {bad}" in out and "(no --version output)" in out


def test_install_fails_when_version_check_fails(tmp_path, monkeypatch, capsys):
    _fake_tools(tmp_path, monkeypatch)

    def boom(path, timeout=5.0):
        raise subprocess.TimeoutExpired([path], timeout)

    monkeypatch.setattr(B, "get_binary",
                        lambda name, log=None: str(tmp_path / f"{name}.exe"))
    monkeypatch.setattr(B, "run_tool_version", boom)
    with pytest.raises(SystemExit) as exc:
        main(["--install"])
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "UNUSABLE" in out and "version check failed" in out


def test_install_reports_versions_when_tools_are_usable(tmp_path, monkeypatch, capsys):
    _fake_tools(tmp_path, monkeypatch)
    monkeypatch.setattr(B, "get_binary",
                        lambda name, log=None: str(tmp_path / f"{name}.exe"))
    monkeypatch.setattr(B, "run_tool_version",
                        lambda p, timeout=5.0: "fd 10.5.2" if "fd" in p else "ripgrep 15.2.0")
    with pytest.raises(SystemExit) as exc:
        main(["--install"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "fd: " in out and "ripgrep 15.2.0" in out


def test_doctor_fails_when_no_binaries(monkeypatch, capsys):
    monkeypatch.setattr(B, "find_existing", lambda spec: None)
    with pytest.raises(SystemExit) as exc:
        main(["--doctor"])
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "fd: not found" in out and "rg: not found" in out


def test_doctor_warns_but_succeeds_when_optional_ilspycmd_is_broken(tmp_path, monkeypatch, capsys):
    fd, rg = _fake_tools(tmp_path, monkeypatch)
    monkeypatch.delenv("FASTSEARCH_ILSPYCMD_PATH", raising=False)
    monkeypatch.setattr("fastsearch_mcp.decompile.find_ilspycmd",
                        lambda: str(tmp_path / "broken_ilspy.exe"))
    monkeypatch.setattr(B, "run_tool_version",
                        lambda p, timeout=5.0: "fd 10.5.2" if p == str(fd)
                        else "ripgrep 15.2.0" if p == str(rg) else "")
    with pytest.raises(SystemExit) as exc:
        main(["--doctor"])
    assert exc.value.code == 0  # ilspycmd is optional; a broken one is only a warning
    out = capsys.readouterr().out
    assert "ilspycmd: optional, unusable" in out
