"""Install the heavy Python environments on the network volume once, then reuse them.

The image carries only the ACE source and the API. PyTorch, vLLM and the CUDA wheels
(~10 GB) and the separate SheetSage2 environment (~5 GB) live in a versioned folder on
the volume, guarded by a completion flag, exactly like the model weights.
"""

import hashlib
import logging
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .engine import ACE
from .volume import lock, read, save

log = logging.getLogger("uvicorn.error")
SCHEMA = 1
TAIL_LINES = 40
COVER_REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements-cover.txt"


@dataclass(frozen=True)
class Runtime:
    ace_python: Path
    cover_python: Path
    # Compiled kernels (vLLM, Triton, Inductor). Lives beside the environments so a
    # rebuilt environment never reuses kernels built against different packages.
    cache: Path


def env_set(ace: Path = ACE, cover: Path = COVER_REQUIREMENTS) -> str:
    """Changes whenever anything that determines the installed packages changes."""
    digest = hashlib.sha256(f"{SCHEMA}:{sys.version_info[:2]}".encode())
    for path in (ace / "uv.lock", ace / "pyproject.toml", cover):
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def _run(args: list[str], *, env: dict[str, str], cwd: Path, logfile: Path) -> None:
    started = time.monotonic()
    log.info("Environment install step: %s", " ".join(args[:3]))
    with logfile.open("a") as out:
        out.write(f"\n$ {' '.join(args)}\n")
        out.flush()
        try:
            subprocess.run(
                args, env=env, cwd=cwd, stdout=out, stderr=subprocess.STDOUT, check=True, timeout=3600
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            # The volume is not readable from outside a worker: show why in the container log.
            out.flush()
            tail = logfile.read_text(errors="replace").splitlines()[-TAIL_LINES:]
            log.error("Environment install step failed; end of %s:\n%s", logfile, "\n".join(tail))
            raise
    log.info("Environment install step done in %.0f s", time.monotonic() - started)


def install_env(root: Path, ace: Path = ACE, cover: Path = COVER_REQUIREMENTS) -> Runtime:
    key = env_set(ace, cover)
    folder = root / "envs" / key
    marker = folder / "runtime.complete.json"
    runtime = Runtime(
        folder / "ace" / "bin" / "python",
        folder / "cover" / "bin" / "python",
        folder / "compile-cache",
    )
    with lock(root / "locks" / "runtime", wait=True):
        if (
            read(marker).get("env_set") == key
            and runtime.ace_python.exists()
            and runtime.cover_python.exists()
        ):
            log.info("Python environments ready on volume (%s)", key)
            return runtime
        marker.unlink(missing_ok=True)
        # No flag means an earlier install died partway. uv trusts installed-package records,
        # so a half-copied environment looks complete to `uv sync`: rebuild both from scratch.
        for env_dir in (folder / "ace", folder / "cover", runtime.cache):
            shutil.rmtree(env_dir, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        cache = root / "uv-cache"
        # No credentials: uv only reads public package indexes.
        env = {k: v for k, v in os.environ.items() if k in ("HOME", "PATH", "LANG", "SSL_CERT_FILE")}
        env.update(
            UV_CACHE_DIR=str(cache),
            UV_PYTHON_INSTALL_DIR=str(root / "python"),  # managed 3.11 must outlive the container
            UV_LINK_MODE="copy",
            UV_HTTP_TIMEOUT="300",
        )
        logfile = folder / "install.log"
        log.info("Installing Python environments on volume (%s); see %s", key, logfile)
        started = time.monotonic()
        _run(
            [
                "uv",
                "sync",
                "--frozen",
                "--no-install-project",
                "--no-dev",
                "--python",
                sys.executable,
                "--extra",
                "pytorch",
                "--extra",
                "vllm",
            ],
            env={**env, "UV_PROJECT_ENVIRONMENT": str(folder / "ace")},
            cwd=ace,
            logfile=logfile,
        )
        _run(
            [
                "uv",
                "venv",
                "--allow-existing",
                "--python",
                "3.11",
                "--managed-python",
                str(folder / "cover"),
            ],
            env=env,
            cwd=folder,
            logfile=logfile,
        )
        _run(
            ["uv", "pip", "install", "--python", str(runtime.cover_python), "-r", str(cover)],
            env=env,
            cwd=folder,
            logfile=logfile,
        )
        # Proves the environments import before the flag can be published.
        _run(
            [str(runtime.ace_python), "-c", "import torch, vllm, transformers"],
            env=env,
            cwd=ace,
            logfile=logfile,
        )
        _run(
            [str(runtime.cover_python), "-c", "import torch, transformers"],
            env=env,
            cwd=folder,
            logfile=logfile,
        )
        save(marker, dict(schema=SCHEMA, env_set=key, completed=time.time()))
        subprocess.run(["rm", "-rf", str(cache)], check=False)
        log.info("Python environments installed in %.0f s", time.monotonic() - started)
    return runtime
