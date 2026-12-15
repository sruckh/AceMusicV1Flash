"""Volume-backed state. Each published checkpoint is an immutable cursor + matching PCM pair."""

import hashlib
import os
import shutil
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from . import ACE_COMMIT
from .bootstrap import MODEL_SET
from .engine import Json
from .media import Storage
from .volume import Busy, lock, read, save

COMPAT = f"1:{ACE_COMMIT}:{MODEL_SET}"
ACTIVE = {"running", "publishing", "transcribing"}


class Jobs:
    def __init__(self, root: Path, storage: Storage):
        self.root = root / "jobs"
        self.root.mkdir(exist_ok=True, parents=True)
        self.storage = storage

    def folder(self, owner: str, rid: str) -> Path:
        return self.root / hashlib.sha256(f"{owner}:{rid}".encode()).hexdigest()

    def lease(self, folder: Path):
        return lock(self.root.parent / "locks" / folder.name)

    def load(self, folder: Path) -> Json:
        state = read(folder / "job.json")
        if not state:
            raise HTTPException(404, "Job not found")
        return state

    def record(self, folder: Path, state: Json, status: str) -> None:
        state.update(status=status, updated=time.time())
        save(folder / "job.json", state)

    def public(self, state: Json) -> Json:
        result = {
            k: state[k]
            for k in (
                "request_id",
                "mode",
                "status",
                "seed",
                "updated",
                "metadata",
                "duration",
                "abc",
                "stage",
                "progress",
            )
            if k in state
        }
        result.update(
            engine="ace_music_v1_flash",
            checkpoint_available=bool(state.get("snapshot"))
            and state["status"] != "cancelled"
            and state.get("compat") == COMPAT,
        )
        if "keys" in state:
            result.update(delivery="s3", **{k: self.storage.url(v) for k, v in state["keys"].items()})
            if "audio_url" in state["keys"]:
                result.update(sample_rate=48000, channels=2)
        return result

    def status(self, folder: Path) -> Json:
        state = self.load(folder)
        if state["status"] in ACTIVE:
            try:
                with self.lease(folder):
                    state = self.load(folder)
                    if state["status"] in ACTIVE:
                        self.record(folder, state, "interrupted")
            except Busy:
                pass
        return self.public(state)

    def signal(self, folder: Path, action: str) -> Json:
        state = self.load(folder)
        if state["status"] not in ("running", "transcribing"):
            if state["status"] == "paused" and action == "cancel":
                with self.lease(folder):
                    state = self.load(folder)
                    if state["status"] != "paused":
                        raise HTTPException(409, "Job changed state")
                    self.record(folder, state, "cancelled")
                    return self.public(state)
            raise HTTPException(409, "No active generation")
        save(folder / "control.json", dict(action=action, run=state["run"]))
        return {"status": "requested", "action": action}

    def restore(self, folder: Path, state: Json, dest: Path) -> Json:
        if state.get("compat") != COMPAT or not state.get("snapshot"):
            raise HTTPException(409, "No compatible checkpoint")
        snap = folder / state["snapshot"]
        dest.mkdir(exist_ok=True)
        for filename in ("audio.f32", state["checkpoint"]):
            shutil.copyfile(snap / filename, dest / filename)
        return dict(
            id=dest.name,
            options=state["options"],
            checkpoint=state["checkpoint"],
            attempt=state["attempt"],
        )

    def snapshot(
        self, folder: Path, state: Json, work: Path, file: str, samples: int, status: str
    ) -> None:
        if (
            Path(file).name != file
            or not file.endswith(".npz")
            or (work / "audio.f32").stat().st_size != samples * 8
        ):
            raise RuntimeError("Inconsistent ACE checkpoint")
        snap = folder / ("snapshot-" + uuid4().hex)
        snap.mkdir()
        for name in ("audio.f32", file):
            with (work / name).open("rb") as src, (snap / name).open("wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
                dst.flush()
                os.fsync(dst.fileno())
        state.update(
            snapshot=snap.name,
            checkpoint=file,
            samples=samples,
            duration=samples / 48000,
            outcome=status,
        )
        self.record(folder, state, "running")
        for prior in folder.glob("snapshot-*"):
            if prior != snap:
                shutil.rmtree(prior, ignore_errors=True)

    @contextmanager
    def source(self, folder: Path, dest: Path) -> Generator[Json, None, None]:
        try:
            with self.lease(folder):
                state = self.load(folder)
                if state["status"] not in ("completed", "paused", "stopped"):
                    raise HTTPException(409, "Source is not ready")
                spec = self.restore(folder, state, dest)
            yield spec
        finally:
            shutil.rmtree(dest, ignore_errors=True)

    def cleanup(self) -> None:
        expiry = time.time() - max(1, int(os.getenv("RETENTION_DAYS", "7"))) * 86400
        for folder in self.root.iterdir():
            if not folder.is_dir() or len(folder.name) != 64:
                continue
            try:
                with self.lease(folder):
                    if (
                        folder.exists()
                        and read(folder / "job.json").get("updated", folder.stat().st_mtime) < expiry
                    ):
                        shutil.rmtree(folder)
            except (Busy, FileNotFoundError):
                continue
