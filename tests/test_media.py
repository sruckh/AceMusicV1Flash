import shutil
import subprocess
import wave
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException

from worker import media


def test_local_b2_signing(monkeypatch):
    for k, value in {
        "B2_ENDPOINT_URL": "https://s3.example.org",
        "B2_BUCKET": "test-bucket",
        "B2_KEY_ID": "test-id",
        "B2_APP_KEY": "not-a-key",
        "B2_REGION": "us-west-004",
        "B2_URL_TTL_SECONDS": "1200",
    }.items():
        monkeypatch.setenv(k, value)
    url = media.Storage().url("ace/job/score.abc")
    parts = urlsplit(url)
    assert parts.path == "/test-bucket/ace/job/score.abc"
    query = parse_qs(parts.query)
    assert query["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert query["X-Amz-Expires"] == ["1200"]
    assert "not-a-key" not in url


def test_disallowed_host_never_fetched(monkeypatch, tmp_path):
    stream = Mock()
    monkeypatch.setattr(media.httpx, "stream", stream)
    monkeypatch.setenv("SOURCE_HOSTS", "files.example.org")
    with pytest.raises(HTTPException):
        media.fetch_audio("https://unapproved.example.org/source", tmp_path / "source")
    stream.assert_not_called()


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs FFmpeg")
def test_real_audio_preflight(tmp_path, monkeypatch):
    def synthetic(url, path):
        with wave.open(str(path), "wb") as data:
            data.setparams((1, 2, 8000, 0, "NONE", ""))
            data.writeframes(bytes(16000))

    run = subprocess.run

    def intercept(command, **kw):
        if command[0] != "/volume/envs/x/cover/bin/python":
            return run(command, **kw)
        assert "--melody-only" in command
        assert kw["env"]["HF_HUB_OFFLINE"] == "1"
        assert kw["env"]["CUDA_VISIBLE_DEVICES"] == ""
        assert not {"HF_TOKEN", "B2_KEY_ID", "ACE_API_KEY"}.intersection(kw["env"])
        assert (Path(kw["cwd"]) / "song.flac").read_bytes().startswith(b"fLaC")
        (Path(kw["cwd"]) / "result.json").write_text('{"abc":"K:C\\nC |"}')

    monkeypatch.setenv("COVER_DEVICE", "cpu")
    monkeypatch.setattr(media, "fetch_audio", synthetic)
    monkeypatch.setattr(subprocess, "run", intercept)
    result = media.transcribe("placeholder", True, tmp_path, Path("/volume/envs/x/cover/bin/python"))
    assert result == {"abc": "K:C\nC |", "duration": 1.0}
