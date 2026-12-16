"""Download only locked files, only on Runpod. No model imports on the API path."""

import hashlib
import json
import logging
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import ACE_COMMIT
from .volume import lock, read, save

log = logging.getLogger("uvicorn.error")
LOCKFILE = Path(__file__).with_name("models.lock")
MODEL_SET = hashlib.sha256(LOCKFILE.read_bytes()).hexdigest()[:16]


@dataclass
class Model:
    repo: str
    revision: str
    files: dict[str, tuple[int, str]] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.repo.split("/")[1]


def models() -> list[Model]:
    specs: list[Model] = []
    for line in LOCKFILE.read_text().splitlines():
        name, *data = line.split()
        if name.startswith("@"):
            specs.append(Model(name[1:], data[0]))
        else:
            specs[-1].files[name] = (int(data[0]), data[1])
    return specs


def verified(path: Path, size: int, digest: str, quick: bool) -> bool:
    if not path.is_file() or path.stat().st_size != size:
        return False
    if quick and size > 64_000_000:
        return True
    # HF metadata uses Git blob IDs for small files and SHA256 for LFS objects.
    h = hashlib.sha1(f"blob {size}\0".encode()) if len(digest) == 40 else hashlib.sha256()
    with path.open("rb") as stream:
        while data := stream.read(4 << 20):
            h.update(data)
    return h.hexdigest() == digest


def redact(text: str, token: str) -> str:
    """Last line of a CLI error, without URLs (which may be signed) or the token."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    last = lines[-1] if lines else "no error output"
    last = re.sub(r"https?://\S+", "<url>", last).replace(token, "<token>")
    return re.sub(r"hf_[A-Za-z0-9]{8,}", "<token>", last)[:300]


def download(model: Model, folder: Path, missing: list[str]) -> None:
    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        raise RuntimeError("HF_TOKEN required for cache misses")
    workers = int(os.getenv("HF_DOWNLOAD_WORKERS", "16"))
    if not 1 <= workers <= 64:
        raise ValueError("HF_DOWNLOAD_WORKERS must be 1..64")
    env = {k: v for k, v in os.environ.items() if k in ("HOME", "PATH", "LANG", "SSL_CERT_FILE")}
    env.update(
        HF_TOKEN=token,
        HF_HUB_OFFLINE="0",
        HF_HUB_DISABLE_TELEMETRY="1",
        HF_HUB_DOWNLOAD_TIMEOUT="120",
        HF_XET_HIGH_PERFORMANCE=os.getenv("HF_XET_HIGH_PERFORMANCE", "1"),
    )
    args = [
        "hf",
        "download",
        model.repo,
        *missing,
        "--revision",
        model.revision,
        "--local-dir",
        str(folder),
        "--max-workers",
        str(workers),
    ]
    for attempt in range(3):
        log.info(
            "Downloading %d missing files from %s (attempt %d)", len(missing), model.repo, attempt + 1
        )
        try:
            result = subprocess.run(
                args,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=1800,
                check=False,
            )
            if result.returncode == 0:
                return
            log.warning("hf download failed: %s", redact(result.stderr or "", token))
        except subprocess.TimeoutExpired:
            log.warning("hf download timed out for %s", model.repo)
        if attempt < 2:
            time.sleep(2 ** (attempt + 1))
    raise RuntimeError(f"hf download failed for {model.repo}; check HF_TOKEN, storage and network")


def ensure(model: Model, folder: Path, quick: bool) -> None:
    folder.mkdir(exist_ok=True, parents=True)
    missing = [
        n for n, (size, digest) in model.files.items() if not verified(folder / n, size, digest, quick)
    ]
    if not missing:
        return
    for name in missing:
        # Remove corrupt final files but retain hf's local partial-download metadata.
        (folder / name).unlink(missing_ok=True)
    download(model, folder, missing)
    for name in missing:
        if not verified(folder / name, *model.files[name], False):
            raise RuntimeError(f"Integrity check failed: {model.repo}/{name}")


def bootstrap(root: Path, hub: Path) -> tuple[Path, Path]:
    flash, *covers = models()
    cached = hub / ("models--" + flash.repo.replace("/", "--")) / "snapshots" / flash.revision
    local = root / "models" / MODEL_SET
    local.mkdir(parents=True, exist_ok=True)
    marker = local / "bootstrap.complete.json"
    full = os.getenv("VERIFY_ALL_WEIGHTS", "0") == "1"
    with lock(root / "locks" / "bootstrap", wait=True):
        try:
            prior = read(marker)
        except json.JSONDecodeError:
            prior = {}
        managed = all(verified(cached / n, *expected, not full) for n, expected in flash.files.items())
        plan = covers if managed else [flash, *covers]
        quick = not full and prior.get("model_set") == MODEL_SET
        marker.unlink(missing_ok=True)
        # Separate repositories share no download paths. Bound both levels of parallelism.
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [
                pool.submit(ensure, m, local / m.name, quick and m.repo in prior.get("local", []))
                for m in plan
            ]
            for task in tasks:
                task.result()
        save(
            marker,
            dict(
                schema=1,
                model_set=MODEL_SET,
                engine=ACE_COMMIT,
                completed=time.time(),
                local=[m.repo for m in plan],
                managed=managed,
                models=[vars(m) for m in [flash, *covers]],
            ),
        )
        log.info("Models verified: Flash=%s, covers=volume", "Runpod cache" if managed else "volume")
    return (cached if managed else local / flash.name), local
