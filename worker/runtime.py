"""Locate ACE's environment in the image; install SheetSage2's on the network volume once.

ACE's PyTorch/vLLM environment is baked into the image (/opt/ace/.venv) and runs from the
container's local disk. Running it from the network volume made every import ~15x slower
(91 s against 6.3 s) and stretched the vLLM engine start past 13 minutes on an RTX 5090.

The SheetSage2 environment (~5 GB, Python 3.11, cover jobs only) stays on the volume, in a
versioned folder guarded by a completion flag, exactly like the model weights.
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

from .engine import ACE, ACE_PYTHON
from .volume import lock, read, save

log = logging.getLogger("uvicorn.error")
SCHEMA = 1
TAIL_LINES = 40
COVER_REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements-cover.txt"


@dataclass(frozen=True)
class Runtime:
    ace_python: Path
    cover_python: Path


def env_set(ace: Path = ACE, cover: Path = COVER_REQUIREMENTS) -> str:
    """Names the volume folder. Kept identical to the layout that also held ACE's
    environment, so volumes that already have the SheetSage2 install reuse it."""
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


def install_env(
    root: Path,
    ace: Path = ACE,
    cover: Path = COVER_REQUIREMENTS,
    ace_python: Path = ACE_PYTHON,
) -> Runtime:
    if not ace_python.exists():
        raise RuntimeError(f"ACE environment missing from the image: {ace_python}")
    key = env_set(ace, cover)
    folder = root / "envs" / key
    marker = folder / "runtime.complete.json"
    runtime = Runtime(ace_python, folder / "cover" / "bin" / "python")
    with lock(root / "locks" / "runtime", wait=True):
        if read(marker).get("env_set") == key and runtime.cover_python.exists():
            log.info("SheetSage2 environment ready on volume (%s)", key)
            return runtime
        marker.unlink(missing_ok=True)
        # No flag means an earlier install died partway. uv trusts installed-package records,
        # so a half-copied environment looks complete: rebuild it from scratch.
        shutil.rmtree(folder / "cover", ignore_errors=True)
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
        log.info("Installing the SheetSage2 environment on volume (%s); see %s", key, logfile)
        started = time.monotonic()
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
        # Proves the environment imports before the flag can be published.
        _run(
            [str(runtime.cover_python), "-c", "import torch, transformers"],
            env=env,
            cwd=folder,
            logfile=logfile,
        )
        save(marker, dict(schema=SCHEMA, env_set=key, completed=time.time()))
        subprocess.run(["rm", "-rf", str(cache)], check=False)
        log.info("SheetSage2 environment installed in %.0f s", time.monotonic() - started)
    return runtime
