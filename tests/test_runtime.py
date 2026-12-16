import subprocess
from pathlib import Path

import pytest

from worker import runtime as rt


@pytest.fixture
def fake(monkeypatch, tmp_path):
    ace = tmp_path / "ace"
    ace.mkdir()
    (ace / "uv.lock").write_text("lock v1")
    (ace / "pyproject.toml").write_text("[project]")
    cover = tmp_path / "requirements-cover.txt"
    cover.write_text("torch==2.8.0")
    calls: list[list[str]] = []
    real_run = subprocess.run

    def run(args, **kw):
        if args[0] == "rm":
            return real_run(args, **kw)
        calls.append(args)
        env = kw["env"]
        assert not {"HF_TOKEN", "B2_APP_KEY", "B2_KEY_ID", "ACE_API_KEY"} & set(env)
        assert env["UV_PYTHON_INSTALL_DIR"].startswith(str(tmp_path / "root"))
        if args[:2] == ["uv", "sync"]:
            target = Path(env["UV_PROJECT_ENVIRONMENT"]) / "bin"
            target.mkdir(parents=True, exist_ok=True)
            (target / "python").write_text("")
            assert kw["cwd"] == ace and "--frozen" in args and "vllm" in args
        if args[:2] == ["uv", "venv"]:
            target = Path(args[-1]) / "bin"
            target.mkdir(parents=True, exist_ok=True)
            (target / "python").write_text("")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setenv("HF_TOKEN", "secret")
    monkeypatch.setenv("B2_APP_KEY", "secret")
    monkeypatch.setattr(rt.subprocess, "run", run)
    return tmp_path / "root", ace, cover, calls


def test_install_once_then_skip(fake):
    root, ace, cover, calls = fake
    first = rt.install_env(root, ace, cover)
    assert first.ace_python.exists() and first.cover_python.exists()
    assert [c[:2] for c in calls[:3]] == [["uv", "sync"], ["uv", "venv"], ["uv", "pip"]]
    installed = len(calls)
    assert rt.install_env(root, ace, cover) == first
    assert len(calls) == installed  # flag present: no reinstall


def test_missing_flag_or_new_lock_reinstalls(fake):
    root, ace, cover, calls = fake
    first = rt.install_env(root, ace, cover)
    (first.ace_python.parents[2] / "runtime.complete.json").unlink()
    stale = first.ace_python.parents[1] / "lib" / "half-copied.py"
    stale.parent.mkdir(parents=True)
    stale.write_text("")
    kernel = first.cache / "triton" / "old-kernel"
    kernel.parent.mkdir(parents=True)
    kernel.write_text("")
    rt.install_env(root, ace, cover)
    assert not stale.exists()  # an interrupted install is rebuilt, not trusted
    assert not kernel.exists()  # kernels built against the old packages go with them
    assert first.cache.parent == first.ace_python.parents[2]
    assert sum(c[:2] == ["uv", "sync"] for c in calls) == 2
    (ace / "uv.lock").write_text("lock v2")
    second = rt.install_env(root, ace, cover)
    assert second != first and sum(c[:2] == ["uv", "sync"] for c in calls) == 3


def test_failed_install_publishes_no_flag(fake, monkeypatch, caplog):
    root, ace, cover, _ = fake

    def fail(args, **kw):
        kw["stdout"].write("ModuleNotFoundError: No module named 'x'\n")
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(rt.subprocess, "run", fail)
    with caplog.at_level("ERROR", logger="uvicorn.error"):
        with pytest.raises(subprocess.CalledProcessError):
            rt.install_env(root, ace, cover)
    assert not list(root.rglob("runtime.complete.json"))
    # The cause reaches the container log, not only install.log on the volume.
    assert "No module named 'x'" in caplog.text
