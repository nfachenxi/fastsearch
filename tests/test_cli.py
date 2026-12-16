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


def test_doctor_reports_optional_java_without_downloading(tmp_path, monkeypatch, capsys):
    """--doctor never triggers a download; missing optional java tooling stays exit 0."""
    from fastsearch_mcp import java_decompile as J
    from fastsearch_mcp import search as S

    _fake_tools(tmp_path, monkeypatch)
    monkeypatch.delenv("FASTSEARCH_ILSPYCMD_PATH", raising=False)
    monkeypatch.setenv("FASTSEARCH_NO_DOWNLOAD", "1")
    monkeypatch.setattr(J, "find_java",
                        lambda: (_ for _ in ()).throw(S.SearchError("no java", "java_missing")))
    monkeypatch.setattr(J, "java_major", lambda java: 21)
    monkeypatch.setattr(J, "locate_backend", lambda tool: None)

    def boom(url, timeout=60):
        raise AssertionError("doctor must not download")

    monkeypatch.setattr(B, "_http_get", boom)
    monkeypatch.setattr(B, "run_tool_version",
                        lambda p, timeout=5.0: "fd 10.5.2" if "fd" in p else "ripgrep 15.2.0")
    with pytest.raises(SystemExit) as exc:
        main(["--doctor"])
    assert exc.value.code == 0  # java/vineflower/cfr are optional; fd/rg fakes are fine
    out = capsys.readouterr().out
    assert "java: optional, not available" in out
    assert "vineflower: optional, not available" in out
    assert "cfr: optional, not available" in out


def test_doctor_reports_java_and_bundled_jars_when_available(tmp_path, monkeypatch, capsys):
    from fastsearch_mcp import java_decompile as J

    fd, rg = _fake_tools(tmp_path, monkeypatch)
    monkeypatch.delenv("FASTSEARCH_ILSPYCMD_PATH", raising=False)
    vf = tmp_path / "vineflower.jar"
    vf.write_bytes(b"vf")
    cfr = tmp_path / "cfr.jar"
    cfr.write_bytes(b"cfr")
    monkeypatch.setattr(J, "find_java", lambda: str(tmp_path / "java.exe"))
    monkeypatch.setattr(J, "java_major", lambda java: 21)
    monkeypatch.setattr(J, "locate_backend", lambda tool: str(vf if tool.name == "vineflower" else cfr))
    monkeypatch.setattr(B, "run_tool_version",
                        lambda p, timeout=5.0: "fd 10.5.2" if p == str(fd)
                        else "ripgrep 15.2.0" if p == str(rg) else "")
    with pytest.raises(SystemExit) as exc:
        main(["--doctor"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert f"java: {tmp_path / 'java.exe'}  (major 21)" in out
    assert f"vineflower: {vf}" in out and f"cfr: {cfr}" in out
