import hashlib
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from worker import ACE_COMMIT
from worker import bootstrap as boot
from worker.engine import compile_cache_env, offline_env


def test_packaging():
    specs = boot.models()
    assert len(specs) == 3 and all(len(m.revision) == 40 for m in specs)
    assert all(len(h) in (40, 64) and size > 0 for m in specs for size, h in m.files.values())
    assert "lm/model.safetensors" in specs[0].files
    assert not any(k.startswith(("lm-", "drafter/")) for k in specs[0].files)
    docker = Path("Dockerfile").read_text()
    assert ACE_COMMIT in docker
    assert "hf download" not in docker and "HF_TOKEN" not in docker
    assert "hf-xet==" in docker
    # hf 1.4.1 imports click; typer>=0.25 no longer installs it. The build runs hf to prove it.
    assert "typer==0.24.0" in docker and "click==" in docker and "hf version" in docker
    # Heavy environments are installed on the volume at runtime, never baked into the image.
    assert not any(w in docker for w in ("uv sync", "torch", "vllm", "/opt/cover"))
    # Runpod's load-balancer pre-build check: a file entrypoint that serves /ping.
    assert 'CMD ["python", "-u", "/app/app.py"]' in docker and "HEALTH_CHECK_PATH=/ping" in docker
    assert "!app.py" in Path(".dockerignore").read_text()
    import app

    assert app.HEALTH_CHECK_PATH == "/ping"


def test_hf_command(monkeypatch, tmp_path):
    runner = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setenv("HF_TOKEN", "test-secret")
    monkeypatch.setenv("B2_APP_KEY", "storage-secret")
    monkeypatch.setenv("HF_DOWNLOAD_WORKERS", "23")
    monkeypatch.setenv("HF_XET_HIGH_PERFORMANCE", "1")
    model = boot.models()[0]
    boot.download(model, tmp_path, ["a", "b"])
    args, kw = runner.call_args
    assert args[0] == [
        "hf",
        "download",
        model.repo,
        "a",
        "b",
        "--revision",
        model.revision,
        "--local-dir",
        str(tmp_path),
        "--max-workers",
        "23",
    ]
    assert "test-secret" not in str(args)
    assert kw["env"]["HF_TOKEN"] == "test-secret"
    assert kw["env"]["HF_XET_HIGH_PERFORMANCE"] == "1"
    assert "B2_APP_KEY" not in kw["env"]
    assert "HF_TOKEN" not in offline_env() and "B2_APP_KEY" not in offline_env()
    cache = compile_cache_env(tmp_path / "kernels")
    assert all(v.startswith(str(tmp_path / "kernels")) for v in cache.values())
    assert {"HOME", "VLLM_CACHE_ROOT", "TRITON_CACHE_DIR", "TORCHINDUCTOR_CACHE_DIR"} <= set(cache)
    assert Path(cache["HOME"]).is_dir()
    monkeypatch.delenv("HF_TOKEN")
    with pytest.raises(RuntimeError, match="HF_TOKEN"):
        boot.download(model, tmp_path, ["a"])
    assert runner.call_count == 1


def test_download_failure_logs_redacted_reason(monkeypatch, tmp_path, caplog):
    error = "Traceback ...\nHTTPError: 401 for https://cdn.example/x?sig=abc token test-secret hf_abcdefghijkl"
    runner = Mock(return_value=subprocess.CompletedProcess([], 1, stderr=error))
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(boot.time, "sleep", lambda _: None)
    monkeypatch.setenv("HF_TOKEN", "test-secret")
    with caplog.at_level("WARNING", logger="uvicorn.error"):
        with pytest.raises(RuntimeError, match="hf download failed"):
            boot.download(boot.models()[1], tmp_path, ["a"])
    assert runner.call_count == 3 and "401" in caplog.text
    assert not any(s in caplog.text for s in ("sig=abc", "test-secret", "hf_abcdefghijkl"))


@pytest.fixture
def fixtures(monkeypatch, tmp_path):
    data = b"test"
    specs = [
        boot.Model("org/" + name, "a" * 40, {"data": (4, hashlib.sha256(data).hexdigest())})
        for name in ["flash", "score", "mert"]
    ]
    monkeypatch.setattr(boot, "models", lambda: specs)
    calls = []

    def fake(spec, folder, files):
        calls.append(spec.name)
        for name in files:
            (folder / name).write_bytes(data)

    monkeypatch.setattr(boot, "download", fake)
    return tmp_path / "app", tmp_path / "hub", calls


def test_cache_and_repair(fixtures):
    root, hub, calls = fixtures
    managed = hub / "models--org--flash" / "snapshots" / ("a" * 40)
    managed.mkdir(parents=True)
    (managed / "data").write_bytes(b"test")
    flash, other = boot.bootstrap(root, hub)
    assert flash == managed and sorted(calls) == ["mert", "score"]
    assert json.loads((other / "bootstrap.complete.json").read_text())["managed"]
    boot.bootstrap(root, hub)
    assert len(calls) == 2
    (other / "score" / "data").write_bytes(b"xxxx")
    boot.bootstrap(root, hub)
    assert len(calls) == 3 and calls[-1] == "score"
    (managed / "data").write_bytes(b"bad")
    local, _ = boot.bootstrap(root, hub)
    assert local != managed and (managed / "data").read_bytes() == b"bad"
    assert calls[-1] == "flash"


def test_first_boot_serialized(fixtures):
    root, hub, calls = fixtures
    with ThreadPoolExecutor(3) as pool:
        result = list(pool.map(lambda _: boot.bootstrap(root, hub), range(3)))
    assert len(set(result)) == 1 and sorted(calls) == ["flash", "mert", "score"]


def test_failure_does_not_publish(fixtures, monkeypatch):
    root, hub, calls = fixtures
    monkeypatch.setattr(boot, "download", lambda *args: None)
    with pytest.raises(RuntimeError, match="Integrity"):
        boot.bootstrap(root, hub)
    assert not list(root.rglob("bootstrap.complete.json"))
