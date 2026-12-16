"""Single-flight client for ACE's v1 model executor (docs/ENGINE_PROTOCOL.md)."""

import json
import logging
import os
import queue
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import HTTPException

log = logging.getLogger("uvicorn.error")
Json = dict[str, Any]
ACE = Path("/opt/ace")
COVER_RUNNER = ACE / "acemusic/cover/sheetsage2_runner.py"


def offline_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k in {"HOME", "LANG", "PATH", "LD_LIBRARY_PATH", "TMPDIR"}
        or k.startswith(("CUDA_", "NVIDIA_", "VLLM_", "TORCH_"))
    }
    env.update(
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        PYTHONUTF8="1",
        PYTHONUNBUFFERED="1",
        VLLM_NO_USAGE_STATS="1",
    )
    return env


def compile_cache_env(cache: Path) -> dict[str, str]:
    """Keep compiled kernels on the volume; the container disk is wiped on every restart."""
    home = cache / "home"  # catches libraries that write to ~/.cache without a setting
    home.mkdir(parents=True, exist_ok=True)
    return dict(
        HOME=str(home),
        VLLM_CACHE_ROOT=str(cache / "vllm"),
        TRITON_CACHE_DIR=str(cache / "triton"),
        TORCHINDUCTOR_CACHE_DIR=str(cache / "inductor"),
    )


class Engine:
    def __init__(self, work: Path):
        self.work = work
        self.versions = work / "versions"
        self.versions.mkdir(parents=True, exist_ok=True)
        self.proc: subprocess.Popen[bytes] | None = None
        self.events: queue.Queue[Json] = queue.Queue()
        self.replies: queue.Queue[Json] = queue.Queue()
        self.serial = 0
        self.ready = False

    def start(self, models: Path, python: Path, cache: Path) -> None:
        cmd = [
            str(python),
            "-m",
            "acemusic.engine",
            "--out",
            str(self.work),
            "--models",
            str(models),
            "--backend",
            "pytorch",
            "--lm-backend",
            "vllm",
            "--bits",
            "16",
            "--audio-device",
            "cuda",
        ]
        self.launch(cmd, ACE, compile_cache_env(cache))

    def launch(self, cmd: list[str], cwd: Path, extra_env: dict[str, str] | None = None) -> None:
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            cwd=cwd,
            env={**offline_env(), **(extra_env or {})},
            start_new_session=True,
        )
        threading.Thread(target=self._listen, daemon=True).start()
        # First start on a fresh volume compiles vLLM kernels (~13 min on an RTX 5090).
        limit = int(os.getenv("ACE_WARMUP_SECONDS", "1800"))
        started = time.monotonic()
        deadline = started + limit
        heartbeat = started + 60
        while time.monotonic() < deadline:
            if time.monotonic() >= heartbeat:
                log.info("ACE engine still warming up (%.0f s of %d s)", heartbeat - started, limit)
                heartbeat += 60
            reply = self.rpc("hello", {})
            if reply["protocol"] != 1:
                raise RuntimeError("ACE executor protocol mismatch")
            status = reply["info"]["readiness"]
            if status == "ready":
                self.ready = True
                return
            if status == "failed":
                break
            time.sleep(1)
        raise RuntimeError("ACE model warmup failed or timed out")

    def _listen(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            for line in self.proc.stdout:
                event = json.loads(line)
                if event["version"] != 1:
                    break
                if "request" in event:
                    self.replies.put(event)
                elif event["kind"] in ("idle", "progress", "finished", "checkpoint", "started"):
                    self.events.put(event)
        finally:
            self.ready = False
            self.replies.put({})
            self.events.put({"kind": "dead"})

    def rpc(self, op: str, data: Json) -> Json:
        assert self.proc and self.proc.stdin
        self.serial += 1
        line = json.dumps(
            dict(version=1, request=self.serial, op=op, data=data), ensure_ascii=False, allow_nan=False
        ).encode()
        if len(line) >= 4 * 1024 * 1024:
            raise HTTPException(422, "ACE request too large")
        try:
            self.proc.stdin.write(line + b"\n")
            self.proc.stdin.flush()
            reply = self.replies.get(timeout=120)
            if reply.get("request") != self.serial:
                raise RuntimeError("Lost ACE protocol synchronization")
        except (OSError, queue.Empty, RuntimeError) as exc:
            self.ready = False
            raise RuntimeError("ACE engine unavailable") from exc
        if "error" in reply:
            if reply.get("error_type") == "invalid":
                raise HTTPException(422, "ACE rejected the options, score or checkpoint")
            raise RuntimeError(f"ACE {op} operation failed")
        return reply["result"]

    def close(self) -> None:
        self.ready = False
        if not self.proc:
            return
        if self.proc.poll() is None:
            assert self.proc.stdin
            self.proc.stdin.close()
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        if self.proc.stdout:
            self.proc.stdout.close()
