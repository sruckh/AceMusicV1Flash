import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from worker import main, service
from worker.engine import Engine
from worker.jobs import Jobs
from worker.media import allowed_url
from worker.service import Channel, Service
from worker.volume import read, save

KEY = "a" * 40
HEADERS = {"x-ace-key": KEY, "x-ace-owner": "user1"}
CREATE = {"request_id": "song", "caption": "guitar", "instrumental": True}


def peer(tmp_path, storage):
    engine = Engine(tmp_path / "work")
    engine.launch(
        [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("executor.py").absolute()),
            str(engine.work),
        ],
        tmp_path,
    )
    return Service(engine, Jobs(tmp_path / "shared", storage), tmp_path, tmp_path / "cover-python")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ACE_API_KEY", KEY)
    storage = Mock()
    storage.upload.side_effect = lambda job, path, mime: job + "/" + path.name
    storage.url.side_effect = lambda key: "https://fake.test/" + key
    main.app.state.service = peer(tmp_path, storage)
    main.app.state.failed = False
    c = TestClient(main.app, headers=HEADERS)
    try:
        yield c
    finally:
        main.service().engine.close()
        c.close()


def test_readiness(client):
    assert client.get("/ping").status_code == 200
    s = main.service()
    main.app.state.service = None
    assert client.get("/ping").status_code == 204
    main.app.state.service = s
    assert client.get("/v1/health", headers={"x-ace-key": "bad"}).status_code == 401
    assert client.get("/v1/version").json()["attribution"].startswith("ACE Music")
    with s.slot:
        assert client.post("/v1/generate", json=CREATE).status_code == 503
        assert client.get("/v1/health").json()["busy"]


def test_create_retry_history_and_retake(client):
    result = client.post("/v1/generate", json=CREATE).json()
    assert result["status"] == "completed" and result["audio_url"].endswith("playback.mp3")
    assert result["master_audio_url"].endswith("master.flac") and result["score_abc_url"].endswith(
        "score.abc"
    )
    assert result["checkpoint_available"] and "K:C" in result["abc"]
    assert client.post("/v1/generate", json=CREATE).json() == result
    storage = main.service().jobs.storage
    assert isinstance(storage, Mock) and storage.upload.call_count == 4
    assert client.post("/v1/generate", json={**CREATE, "caption": "changed"}).status_code == 409
    assert client.get("/v1/jobs/song/result").json() == result
    assert client.get("/v1/jobs/song", headers={"x-ace-owner": "different"}).status_code == 404
    cuts: list[dict[str, object]] = [{"seconds": 0.0}, {"abc_prefix": "X:1\nM:4/4\nK:C\nC D E F |"}]
    for i, cut in enumerate(cuts):
        branch = client.post(
            "/v1/retake", json=dict(request_id=f"branch{i}", source_id="song", seed=9, **cut)
        ).json()
        assert branch["seed"] == 9 and branch["status"] == "completed"
    assert client.get("/v1/jobs/song").json() == result


def test_score_and_cover(client, monkeypatch):
    abc = "X:1\nK:D\nD2 F2 |"
    assert client.post("/v1/score/validate", json={"request_id": "v", "abc": "bad"}).status_code == 422
    assert client.post("/v1/score/validate", json={"request_id": "v", "abc": abc}).json()["valid"]
    assert client.post("/v1/score/render", json={**CREATE, "abc": abc}).json()["abc"] == abc
    score = client.post("/v1/score/generate", json={**CREATE, "request_id": "score"}).json()
    assert "audio_url" not in score and score["score_abc_url"]
    mock = Mock(return_value={"duration": 30, "abc": abc})
    monkeypatch.setattr(service, "transcribe", mock)
    params = {
        "source_audio": "https://fake.test/a?token=secret",
        "preserve": "melody_only",
        "request_id": "tx",
    }
    tx = client.post("/v1/score/transcribe", json=params).json()
    assert tx["abc"] == abc and "audio_url" not in tx
    cover = client.post("/v1/cover", json={**CREATE, **params, "request_id": "c"}).json()
    assert cover["abc"] == abc and cover["audio_url"] and mock.call_args.args[1]
    jobs = main.service().jobs
    state = read(jobs.folder("user1", "c") / "job.json")
    assert "token=secret" not in str(state) and state["options"]["duration"] == 30


def test_normal_abc_from_checkpoint(client):
    result = client.post("/v1/generate", json={**CREATE, "caption": "normal"}).json()
    assert result["abc"].startswith("X:") and result["score_abc_url"]


def test_paused_stop_exports_partial_audio(client):
    with client.websocket_connect("/v1/stream", headers=HEADERS) as ws:
        ws.send_json({"op": "generate", "input": {**CREATE, "caption": "wait", "streaming": False}})
        assert ws.receive_json()["event"] == "accepted"
        ws.send_json({"action": "pause"})
        while (msg := ws.receive_json())["event"] != "result":
            assert msg["event"] != "error"
    result = client.post("/v1/jobs/song/stop").json()
    assert result["status"] == "stopped" and result["audio_url"]


def test_batch(client):
    result = client.post("/v1/variations", json={**CREATE, "count": 3, "seed": 42}).json()
    assert [x["seed"] for x in result["variations"]] == [42, 43, 44]


def test_stream(client):
    with client.websocket_connect("/v1/stream", headers=HEADERS) as ws:
        ws.send_json({"op": "generate", "input": CREATE})
        events = []
        while True:
            msg = ws.receive_json()
            events.append(msg["event"])
            if msg["event"] == "audio":
                assert ws.receive_bytes() == bytes(80)
            if msg["event"] == "result":
                break
        assert {"audio", "abc_final", "checkpoint_saved", "uploading"} <= set(events)
        assert msg["result"]["status"] == "completed"


def test_resume_different_worker(client, tmp_path):
    with client.websocket_connect("/v1/stream", headers=HEADERS) as ws:
        ws.send_json({"op": "generate", "input": {**CREATE, "caption": "wait", "streaming": False}})
        assert ws.receive_json()["event"] == "accepted"
        ws.send_json({"action": "pause"})
        while (msg := ws.receive_json())["event"] != "result":
            assert msg["event"] != "error"
        assert msg["result"]["status"] == "paused"
    old = main.service()
    old.engine.close()
    main.app.state.service = peer(tmp_path, old.jobs.storage)
    resumed = client.post("/v1/jobs/song/resume").json()
    assert resumed["duration"] == 20 / 48000 and resumed["status"] == "completed"
    assert client.post("/v1/jobs/song/resume").status_code == 409


@pytest.mark.parametrize("action,status", [("cancel", "cancelled"), ("stop", "stopped")])
def test_control(client, action, status):
    with client.websocket_connect("/v1/stream", headers=HEADERS) as ws:
        ws.send_json({"op": "generate", "input": {**CREATE, "caption": "wait", "streaming": False}})
        assert ws.receive_json()["event"] == "accepted"
        assert client.post("/v1/jobs/song/" + action).json()["status"] == "requested"
        while (msg := ws.receive_json())["event"] != "result":
            assert msg["event"] != "error"
        assert msg["result"]["status"] == status
        assert ("audio_url" in msg["result"]) == (action == "stop")


def test_periodic_checkpoint_and_interrupted_upload(client, monkeypatch):
    s = main.service()
    monkeypatch.setattr(s, "interval", 0.1)
    assert isinstance(s.jobs.storage, Mock)
    s.jobs.storage.upload.side_effect = RuntimeError("fake network error")
    assert (
        client.post("/v1/generate", json={**CREATE, "caption": "wait", "streaming": False}).status_code
        == 500
    )
    state = s.jobs.folder("user1", "song") / "job.json"
    assert read(state)["attempt"] == 2 and read(state)["status"] == "failed"
    s.jobs.storage.upload.side_effect = lambda job, path, mime: path.name
    assert client.post("/v1/jobs/song/resume").json()["status"] == "completed"
    assert read(state)["attempt"] == 2


def test_expiry_not_while_locked(client):
    client.post("/v1/generate", json=CREATE)
    jobs = main.service().jobs
    path = jobs.folder("user1", "song")
    save(path / "job.json", dict(updated=time.time() - 20 * 86400))
    with jobs.lease(path):
        jobs.cleanup()
        assert path.exists()
    jobs.cleanup()
    assert not path.exists()


@pytest.mark.parametrize(
    "extra",
    [
        {"abc": False},
        {"duration": 601},
        {"request_id": "../bad"},
        {"lyrics": "conflict"},
        {"model": "other"},
        {"count": 2},
        {"seed": -3},
    ],
)
def test_invalid_input(client, extra):
    assert client.post("/v1/generate", json={**CREATE, **extra}).status_code == 422


def test_sources(monkeypatch):
    monkeypatch.setenv("SOURCE_HOSTS", "files.example.org")
    assert allowed_url("https://files.example.org/a?sig=b")
    for url in [
        "http://files.example.org/a",
        "https://files.example.org:90/",
        "https://files.example.org@evil.net",
        "https://evil.net@files.example.org",
        "file:///etc/passwd",
        "https://127.0.0.1/x",
    ]:
        assert not allowed_url(url)


def test_disconnect():
    ch = Channel(Mock(side_effect=ConnectionError))
    ch.emit({"event": "progress"})
    assert ch.action == "pause" and ch.send is None
