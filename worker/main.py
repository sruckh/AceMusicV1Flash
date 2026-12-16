import asyncio
import hmac
import logging
import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal, get_args

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.requests import HTTPConnection

from . import ACE_COMMIT, VERSION
from .bootstrap import MODEL_SET, bootstrap
from .engine import Engine, Json
from .jobs import Jobs
from .media import Storage, gpu_free_mib
from .runtime import install_env
from .schema import Id, Operation, Song
from .service import Channel, Service
from .volume import Busy

log = logging.getLogger("uvicorn.error")


def initialize(engine: Engine) -> Service:
    if len(os.getenv("ACE_API_KEY", "")) < 32:
        raise RuntimeError("Set a strong ACE_API_KEY of at least 32 characters")
    volume = Path(os.getenv("VOLUME_ROOT", "/runpod-volume"))
    if not volume.is_absolute() or not volume.is_mount():
        raise RuntimeError("Attach a shared network volume at VOLUME_ROOT")
    if gpu_free_mib() < 22000:
        raise RuntimeError("Use a dedicated 24GB or larger NVIDIA GPU")
    root = volume / "acemusic-v1-flash"
    jobs = Jobs(root, Storage())
    jobs.cleanup()
    # Models and Python environments live on the volume; fetch whatever is missing in parallel.
    with ThreadPoolExecutor(max_workers=2) as pool:
        models = pool.submit(bootstrap, root, volume / "huggingface-cache/hub")
        environments = pool.submit(install_env, root)
        try:
            flash, covers = models.result()
        except Exception:
            # Report now: leaving the block still waits for the environment install to end.
            log.exception("Model download failed; worker will not become ready")
            raise
        runtime = environments.result()
    engine.start(flash, runtime.ace_python, runtime.cache)
    return Service(engine, jobs, covers, runtime.cover_python)


@asynccontextmanager
async def lifespan(app: FastAPI):
    with tempfile.TemporaryDirectory(prefix="ace-") as tmp:
        engine = Engine(Path(tmp))
        app.state.service = None
        app.state.failed = False

        async def boot():
            try:
                app.state.service = await asyncio.to_thread(initialize, engine)
            except Exception:
                log.exception("Worker startup failed")
                app.state.failed = True

        async def reap():
            while True:
                await asyncio.sleep(3600)
                if app.state.service:
                    await asyncio.to_thread(app.state.service.jobs.cleanup)

        startup = asyncio.create_task(boot())
        cleanup = asyncio.create_task(reap())
        try:
            yield
        finally:
            cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup
            await startup
            await asyncio.to_thread(engine.close)


app = FastAPI(
    title="ACE Music V1 Flash",
    version=VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def owner(conn: HTTPConnection) -> str:
    key = os.getenv("ACE_API_KEY", "")
    if not key or not hmac.compare_digest(key.encode(), conn.headers.get("x-ace-key", "").encode()):
        raise HTTPException(401, "Invalid application key")
    value = conn.headers.get("x-ace-owner", "")
    if not re.fullmatch("[a-zA-Z0-9_-]{1,80}", value):
        raise HTTPException(400, "Missing or invalid X-ACE-Owner")
    return value


def service() -> Service:
    s = app.state.service
    if not s or not s.engine.ready:
        raise HTTPException(503, "Worker not ready")
    return s


@app.get("/ping")
async def ping():
    s = app.state.service
    if app.state.failed or (s and not s.engine.ready):
        return Response(status_code=503)
    return Response(status_code=200 if s else 204)


@app.exception_handler(Busy)
async def conflict(request: Request, exc: Busy):
    return JSONResponse({"detail": "Job is in use"}, status_code=409)


@app.exception_handler(RequestValidationError)
async def invalid(request: Request, exc: RequestValidationError):
    return JSONResponse(
        {"detail": "Invalid input", "fields": [e["loc"] for e in exc.errors()[:8]]}, status_code=422
    )


@app.get("/v1/health", dependencies=[Depends(owner)])
def health():
    return {"ready": True, "busy": service().slot.locked()}


@app.get("/v1/version", dependencies=[Depends(owner)])
def version():
    return dict(
        worker=VERSION, engine=ACE_COMMIT, models=MODEL_SET, attribution="ACE Music https://acemusic.ai"
    )


@app.get("/v1/capabilities", dependencies=[Depends(owner)])
def capabilities():
    return dict(
        operations=get_args(Operation),
        duration_max=600,
        abc="always",
        max_variations=8,
        formats=["flac", "mp3", "abc"],
        pcm="f32le",
        channels=2,
        sample_rate=48000,
    )


@app.get("/v1/jobs/{rid}")
@app.get("/v1/jobs/{rid}/result")
def status(rid: Id, user: str = Depends(owner)):
    jobs = service().jobs
    return jobs.status(jobs.folder(user, rid))


@app.post("/v1/jobs/{rid}/resume")
def resume(rid: Id, user: str = Depends(owner)):
    return service().execute(user, "resume", Song.model_validate({"request_id": rid}), Channel())


@app.post("/v1/jobs/{rid}/{action}")
def control(rid: Id, action: Literal["pause", "stop", "cancel"], user: str = Depends(owner)):
    jobs = service().jobs
    folder = jobs.folder(user, rid)
    if action == "stop" and jobs.load(folder)["status"] == "paused":
        return service().execute(
            user, "finish_paused", Song.model_validate({"request_id": rid}), Channel()
        )
    return jobs.signal(folder, action)


def operation(mode: str):
    def run(song: Song, user: str = Depends(owner)):
        try:
            return service().execute(user, mode, song, Channel())
        except (HTTPException, Busy):
            raise
        except Exception as exc:
            log.error("Operation %s failed: %s", mode, type(exc).__name__)
            raise HTTPException(500, "Inference or delivery failed; check job status") from exc

    return run


for mode in get_args(Operation):
    if mode != "resume":
        app.add_api_route("/v1/" + mode, operation(mode), methods=["POST"], name=mode)


@app.websocket("/v1/stream")
async def stream(ws: WebSocket):
    try:
        user = owner(ws)
    except HTTPException:
        await ws.close(code=1008)
        return
    await ws.accept()
    loop = asyncio.get_running_loop()

    def send(message: Json | bytes):
        coro = ws.send_bytes(message) if isinstance(message, bytes) else ws.send_json(message)
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            future.result(timeout=10)
        except Exception:
            future.cancel()
            raise

    ch = Channel(send)

    async def commands():
        try:
            while True:
                msg = await ws.receive_json()
                if isinstance(msg, dict) and msg.get("action") in ("pause", "cancel", "stop"):
                    ch.action = msg["action"]
                    return
        except (WebSocketDisconnect, ValueError, RuntimeError, KeyError):
            ch.send = None
            ch.action = "pause"

    try:
        async with asyncio.timeout(20):
            data = await ws.receive_json()
        if not isinstance(data, dict) or data.get("op") not in get_args(Operation):
            raise HTTPException(422, "Invalid operation")
        song = Song.model_validate(data.get("input"))
        reader = asyncio.create_task(commands())
        try:
            response = await asyncio.to_thread(service().execute, user, data["op"], song, ch)
        finally:
            reader.cancel()
            with suppress(asyncio.CancelledError):
                await reader
        if ch.send:
            await ws.send_json({"event": "result", "result": response})
    except (WebSocketDisconnect, asyncio.CancelledError):
        ch.action = "pause"
        return
    except Exception as e:
        code = (
            409
            if isinstance(e, Busy)
            else 422
            if isinstance(e, (ValidationError, ValueError, KeyError, TimeoutError))
            else 500
        )
        if isinstance(e, HTTPException):
            code = e.status_code
        log.warning("Stream stopped: %s (%d)", type(e).__name__, code)
        if ch.send:
            with suppress(RuntimeError, WebSocketDisconnect):
                await ws.send_json(
                    dict(
                        event="error",
                        code=code,
                        detail=e.detail if isinstance(e, HTTPException) else "Stream request failed",
                    )
                )
    with suppress(RuntimeError, WebSocketDisconnect):
        await ws.close()


def serve() -> None:
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000")),
        ws_max_size=512 * 1024,
        access_log=False,
    )


if __name__ == "__main__":
    serve()
