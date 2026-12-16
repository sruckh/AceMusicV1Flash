import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import boto3
import httpx
from botocore.config import Config
from fastapi import HTTPException

from .engine import COVER_RUNNER, Json, offline_env


def allowed_url(url: str) -> bool:
    try:
        p = urlsplit(url)
        allowed = {s.strip().lower() for s in os.getenv("SOURCE_HOSTS", "").split(",") if s.strip()}
        return bool(
            p.scheme == "https"
            and p.hostname in allowed
            and p.port in (443, None)
            and p.netloc.lower() in (p.hostname, f"{p.hostname}:443")
            and not p.fragment
            and not any(c in url for c in "\r\n\\\t ")
        )
    except ValueError:
        return False


def fetch_audio(url: str, target: Path) -> None:
    if not allowed_url(url):
        raise HTTPException(422, "Use a signed HTTPS URL on an approved source host")
    deadline = time.monotonic() + 60
    try:
        with (
            httpx.stream(
                "GET",
                url,
                timeout=15,
                follow_redirects=False,
                trust_env=False,
                headers={"Accept-Encoding": "identity"},
            ) as r,
            target.open("wb") as f,
        ):
            if r.status_code != 200:
                raise HTTPException(422, "Source download rejected")
            for data in r.iter_raw(65536):
                if f.tell() + len(data) > 64 * 1024**2 or time.monotonic() > deadline:
                    raise HTTPException(413, "Recording exceeds size or download limit")
                f.write(data)
    except httpx.HTTPError as e:
        raise HTTPException(422, "Source download failed") from e


def transcribe(url: str, melody_only: bool, models: Path, python: Path) -> Json:
    # Decode only a small allowlist of audio containers, with no network demuxing.
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        src, audio, result = root / "source", root / "song.flac", root / "result.json"
        fetch_audio(url, src)
        env = offline_env()
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-protocol_whitelist",
            "file",
            "-format_whitelist",
            "mp3,wav,flac,ogg,mov,matroska,aac",
            "-i",
            str(src),
            "-map",
            "0:a:0",
            "-vn",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-t",
            "601",
            "-map_metadata",
            "-1",
            str(audio),
        ]
        try:
            subprocess.run(cmd, check=True, timeout=60, env=env, stderr=subprocess.DEVNULL)
            duration = float(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "format=duration",
                        "-of",
                        "csv=p=0",
                        str(audio),
                    ],
                    timeout=10,
                    env=env,
                )
            )
            if not 0.08 <= duration <= 600:
                raise ValueError
        except (ValueError, subprocess.SubprocessError) as exc:
            raise HTTPException(422, "Expected a decodable recording up to 600 seconds") from exc
        cmd = [
            str(python),
            str(COVER_RUNNER),
            "--root",
            str(models),
            "--audio",
            str(audio),
            "--out",
            str(root / "score"),
            "--result",
            str(result),
        ]
        if melody_only:
            cmd.append("--melody-only")
        # On a 24GB worker protect Flash's resident CUDA allocation.
        if os.getenv("COVER_DEVICE", "auto") == "cpu" or (
            os.getenv("COVER_DEVICE", "auto") == "auto" and gpu_free_mib() < 7500
        ):
            env["CUDA_VISIBLE_DEVICES"] = ""
        subprocess.run(cmd, check=True, timeout=600, env=env, cwd=folder)
        report = json.loads(result.read_text())
        if not report.get("abc") or report.get("abc_error"):
            raise HTTPException(422, "Could not extract the score")
        return {"abc": report["abc"], "duration": duration}


def gpu_free_mib() -> int:
    return int(
        subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            timeout=10,
            env=offline_env(),
        ).splitlines()[0]
    )


class Storage:
    def __init__(self) -> None:
        self.bucket = os.environ["B2_BUCKET"]
        self.prefix = os.getenv("B2_PREFIX", "acemusic-v1-flash").strip("/")
        self.ttl = int(os.getenv("B2_URL_TTL_SECONDS", "86400"))
        if not 60 <= self.ttl <= 604800 or not os.environ["B2_ENDPOINT_URL"].startswith("https://"):
            raise ValueError("Check B2 TTL and HTTPS endpoint")
        self.client = boto3.client(
            "s3",
            endpoint_url=os.environ["B2_ENDPOINT_URL"],
            region_name=os.environ["B2_REGION"],
            aws_access_key_id=os.environ["B2_KEY_ID"],
            aws_secret_access_key=os.environ["B2_APP_KEY"],
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                connect_timeout=5,
                read_timeout=60,
                retries={"max_attempts": 3},
            ),
        )

    def upload(self, job: str, path: Path, mime: str) -> str:
        key = f"{self.prefix}/{job}/{path.name}"
        self.client.upload_file(str(path), self.bucket, key, ExtraArgs={"ContentType": mime})
        return key

    def url(self, key: str) -> str:
        return self.client.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=self.ttl
        )
