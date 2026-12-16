"""Each active request owns the GPU until ACE reports idle. Never queue unbounded work."""

import hashlib
import json
import os
import queue
import secrets
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from .engine import Engine, Json
from .jobs import ACTIVE, COMPAT, Jobs
from .media import transcribe
from .schema import Song
from .volume import read


class Channel:
    def __init__(self, send: Callable[[Json | bytes], None] | None = None):
        self.send = send
        self.deadline = time.monotonic() + (3600 if send else 240)
        self.action = ""

    def emit(self, event: Json | bytes) -> None:
        if self.send:
            try:
                self.send(event)
            except Exception:
                self.send = None
                self.action = self.action or "pause"

    def control(self, folder: Path, state: Json) -> str:
        if self.action:
            return self.action
        signal = read(folder / "control.json")
        if signal.get("run") == state["run"]:
            return signal["action"]
        return "pause" if time.monotonic() >= self.deadline else ""


class Service:
    def __init__(self, engine: Engine, jobs: Jobs, models: Path, cover_python: Path):
        self.engine, self.jobs, self.models = engine, jobs, models
        self.cover_python = cover_python
        self.slot = threading.Lock()
        self.interval = max(30, int(os.getenv("CHECKPOINT_SECONDS", "90")))

    def execute(self, owner: str, mode: str, song: Song, ch: Channel) -> Json:
        song.validate_mode(mode)
        if not self.engine.ready or not self.slot.acquire(blocking=False):
            raise HTTPException(503, "Worker unavailable", headers={"Retry-After": "3"})
        try:
            if mode == "score/validate":
                score = self.engine.rpc("normalize", song.options(mode))["options"]["score"]
                return dict(valid=True, abc=score, trimmed=score.strip() != song.abc.strip())
            if mode != "variations":
                return self._one(owner, mode, song, ch)
            # Individual stable IDs permit a partially completed batch to be retried safely.
            results = []
            for i in range(song.count):
                variant = song.model_copy(
                    update={
                        "request_id": f"{song.request_id}-v{i + 1}",
                        "count": 1,
                        "seed": None if song.seed is None else (song.seed + i) % 2**32,
                    }
                )
                result = self._one(owner, "generate", variant, ch)
                results.append(result)
                ch.emit({"event": "variation", "result": result})
                if result["status"] != "completed" or time.monotonic() >= ch.deadline or ch.action:
                    break
            done = len(results) == song.count and all(r["status"] == "completed" for r in results)
            return dict(status="completed" if done else "partial", variations=results)
        finally:
            self.slot.release()

    def _one(self, owner: str, mode: str, song: Song, ch: Channel) -> Json:
        folder = self.jobs.folder(owner, song.request_id)
        with self.jobs.lease(folder):
            folder.mkdir(exist_ok=True)
            state = read(folder / "job.json")
            fingerprint = hashlib.sha256((mode + song.model_dump_json()).encode()).hexdigest()
            if mode in ("resume", "finish_paused"):
                if mode == "finish_paused" and state.get("status") != "paused":
                    raise HTTPException(409, "Job is not paused")
                if not state:
                    raise HTTPException(404, "Job not found")
                if (
                    state["status"] not in ACTIVE | {"paused", "interrupted", "failed"}
                    or not state.get("snapshot")
                    or state.get("compat") != COMPAT
                ):
                    raise HTTPException(409, "No resumable checkpoint")
            elif state:
                if state["fingerprint"] != fingerprint:
                    raise HTTPException(409, "Request ID already used with different inputs")
                if state["status"] in ACTIVE:
                    self.jobs.record(folder, state, "interrupted")
                return self.jobs.public(state)
            else:
                state = dict(
                    request_id=song.request_id,
                    fingerprint=fingerprint,
                    compat=COMPAT,
                    mode=mode,
                    attempt=0,
                )
            state.update(run=uuid4().hex, stage="preparing")
            self.jobs.record(folder, state, "running")
            ch.emit({"event": "accepted", "request_id": song.request_id})
            work = self.engine.versions / folder.name
            work.mkdir()
            try:
                if mode in ("resume", "finish_paused"):
                    spec = self.jobs.restore(folder, state, work)
                    ch.emit({"event": "restored", "samples": state["samples"]})
                    if mode == "finish_paused":
                        return self._publish(folder, work, state, "stopped", ch)
                    if state["outcome"] == "complete":
                        return self._publish(folder, work, state, "completed", ch)
                elif mode == "retake":
                    spec = self._retake(owner, song, work)
                else:
                    options = song.options(mode)
                    if song.source_audio:
                        self.jobs.record(folder, state, "transcribing")
                        ch.emit({"event": "transcribing"})
                        report = transcribe(
                            song.source_audio,
                            song.preserve == "melody_only",
                            self.models,
                            self.cover_python,
                        )
                        state.update(report)
                        ch.emit({"event": "abc_final", "text": report["abc"]})
                        if ch.control(folder, state) == "cancel":
                            self.jobs.record(folder, state, "cancelled")
                            return self.jobs.public(state)
                        if mode == "score/transcribe":
                            return self._publish(folder, work, state, "completed", ch)
                        options.update(score=report["abc"], duration=song.duration or report["duration"])
                    options = self.engine.rpc("normalize", options)["options"]
                    spec = {"id": work.name, "options": options}
                state.update(options=spec["options"], seed=spec["options"]["seed"])
                if spec["options"].get("score") and not song.abc_prefix:
                    state["abc"] = spec["options"]["score"]
                self.jobs.record(folder, state, "running")
                status = self._generate(folder, work, state, spec, ch)
                if status in ("paused", "cancelled"):
                    self.jobs.record(folder, state, status)
                    return self.jobs.public(state)
                return self._publish(folder, work, state, status, ch)
            except Exception:
                self.jobs.record(folder, state, "failed")
                raise
            finally:
                if self.engine.ready:
                    shutil.rmtree(work, ignore_errors=True)

    def _retake(self, owner: str, song: Song, work: Path) -> Json:
        assert song.source_id
        src = self.jobs.folder(owner, song.source_id)
        with self.jobs.source(src, self.engine.versions / src.name) as source:
            data: Json = dict(
                source=source,
                id=work.name,
                attempt=0,
                seed=song.seed if song.seed is not None else secrets.randbits(32),
            )
            if song.seconds is not None:
                data["seconds"] = song.seconds
            else:
                data["abc_prefix"] = song.abc_prefix
                data["music"] = True
            branch = self.engine.rpc("retake", data)
        # Retake publishes progress for the copied prefix before the RPC response.
        return dict(id=work.name, options=branch["options"], checkpoint=branch["checkpoint"])

    def _generate(self, folder: Path, work: Path, state: Json, spec: Json, ch: Channel) -> str:
        while True:
            state["attempt"] += 1
            spec["attempt"] = state["attempt"]
            self.engine.rpc("start", {"jobs": [spec]})
            try:
                command, checkpoint = self._drain(folder, work, state, spec, ch)
            except Exception:
                # Never reuse an executor if the stream stopped before idle.
                self.engine.ready = False
                self.engine.close()
                raise
            if not checkpoint or checkpoint["status"] not in ("paused", "complete"):
                raise RuntimeError("ACE generation failed")
            self.jobs.snapshot(
                folder, state, work, checkpoint["file"], checkpoint["samples"], checkpoint["status"]
            )
            ch.emit(dict(event="checkpoint_saved", samples=state["samples"]))
            command = ch.control(folder, state) or command
            if command == "cancel":
                return "cancelled"
            if checkpoint["status"] == "complete":
                return "completed"
            if command != "checkpoint":
                return "stopped" if command == "stop" else "paused"
            spec["checkpoint"] = state["checkpoint"]

    def _drain(self, folder: Path, work: Path, state: Json, spec: Json, ch: Channel) -> tuple[str, Json]:
        checkpoint: Json = {}
        command = ""
        started = last_event = time.monotonic()
        poll = update = 0.0
        seq = 0
        while True:
            now = time.monotonic()
            if now - last_event > 300 or now - started > self.interval + 360:
                raise RuntimeError("ACE stopped responding")
            if now >= poll and not command:
                command = ch.control(folder, state)
                if not command and now - started >= self.interval:
                    # The upstream executor flushes its resumable cursor only at safe pause/end.
                    command = "checkpoint"
                if command:
                    self.engine.rpc("cancel", dict(id=spec["id"], attempt=spec["attempt"]))
                poll = now + 0.4
            try:
                event = self.engine.events.get(timeout=0.25)
            except queue.Empty:
                continue
            last_event = now
            kind = event["kind"]
            if kind == "dead":
                raise RuntimeError("ACE executor exited")
            if kind == "idle":
                return command, checkpoint
            if event.get("job") != spec["id"] or event.get("attempt") != spec["attempt"]:
                continue
            seq += 1
            if event["sequence"] != seq:
                raise RuntimeError("ACE progress out of sequence")
            if kind == "checkpoint":
                checkpoint = event
            if kind != "progress":
                continue
            data = event["data"]
            name = data["event"]
            if name == "audio" and ch.send and spec["options"]["streaming"]:
                self._audio(work, data, ch)
            elif name in (
                "generation_progress",
                "metadata",
                "abc",
                "abc_final",
                "stage_end",
                "plan",
                "first_pcm",
            ):
                if name == "generation_progress":
                    state.update(stage=data["stage"], progress=data)
                elif name == "metadata":
                    state["metadata"] = data["metadata"]
                elif name == "abc_final":
                    state["abc"] = data["text"]
                ch.emit(data)
                if now >= update:
                    self.jobs.record(folder, state, "running")
                    update = now + 2

    @staticmethod
    def _audio(work: Path, data: Json, ch: Channel) -> None:
        ch.emit(data)
        remaining = (data["end"] - data["start"]) * 8
        with (work / "audio.f32").open("rb") as f:
            f.seek(data["start"] * 8)
            while remaining > 0 and ch.send:
                part = f.read(min(remaining, 192000))
                if not part:
                    raise RuntimeError("Missing PCM samples")
                remaining -= len(part)
                ch.emit(part)

    def _publish(self, folder: Path, work: Path, state: Json, status: str, ch: Channel) -> Json:
        self.jobs.record(folder, state, "publishing")
        keys = {}
        files: dict[str, tuple[str, str]] = {}
        samples = state.get("samples", 0)
        if not state.get("abc") and state.get("checkpoint") and status == "completed":
            state["abc"] = self.engine.rpc(
                "score", dict(id=work.name, checkpoint=state["checkpoint"], samples=samples)
            )["abc"]
        if state.get("abc"):
            (work / "score.abc").write_text(state["abc"])
            files["score_abc_url"] = ("score.abc", "text/plain; charset=utf-8")
        if samples:
            ch.emit({"event": "encoding"})
            for field, file, fmt, mime in [
                ("master_audio_url", "master.flac", "flac", "audio/flac"),
                ("audio_url", "playback.mp3", "mp3", "audio/mpeg"),
            ]:
                self.engine.rpc("export", dict(id=work.name, samples=samples, file=file, format=fmt))
                files[field] = (file, mime)
        metadata = self.jobs.public({**state, "status": status})
        metadata.pop("abc", None)
        (work / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False))
        files["metadata_url"] = ("metadata.json", "application/json")
        ch.emit({"event": "uploading"})
        for field, (filename, mime) in files.items():
            keys[field] = self.jobs.storage.upload(folder.name, work / filename, mime)
        state["keys"] = keys
        self.jobs.record(folder, state, status)
        return self.jobs.public(state)
