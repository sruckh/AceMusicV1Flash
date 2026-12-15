"""Opt-in billable smoke test. Does not print credentials, signed URLs or audio."""

import json
import os
import re
import time
import uuid

import httpx
from websockets.sync.client import connect


def main() -> None:
    endpoint = os.environ["RUNPOD_ENDPOINT_ID"]
    if not re.fullmatch("[a-zA-Z0-9-]+", endpoint):
        raise ValueError("Use a Runpod endpoint ID, not a URL")
    host = endpoint + ".api.runpod.ai"
    headers = {
        "Authorization": "Bearer " + os.environ["RUNPOD_API_KEY"],
        "X-ACE-Key": os.environ["ACE_API_KEY"],
        "X-ACE-Owner": "smoke",
    }
    deadline = time.monotonic() + 1200
    while time.monotonic() < deadline:
        try:
            response = httpx.get("https://" + host + "/ping", headers=headers, timeout=20)
            if response.status_code == 200:
                break
            if response.status_code in (401, 403):
                raise RuntimeError("Runpod rejected credentials")
        except httpx.TransportError:
            pass
        time.sleep(8)
    else:
        raise TimeoutError("No ready worker")
    rid = "smoke-" + uuid.uuid4().hex
    print("Request:", rid, flush=True)
    request = {
        "op": "generate",
        "input": {
            "request_id": rid,
            "caption": "Acoustic guitar and warm strings",
            "instrumental": True,
            "duration": 30,
            "seed": 42,
        },
    }
    total = 0
    with connect("wss://" + host + "/v1/stream", additional_headers=headers, open_timeout=120) as ws:
        ws.send(json.dumps(request))
        while True:
            data = ws.recv(timeout=300)
            if isinstance(data, bytes):
                total += len(data)
                continue
            event = json.loads(data)
            if event["event"] == "error":
                raise RuntimeError("Worker rejected generation: " + str(event["code"]))
            if event["event"] == "result":
                result = event["result"]
                break
    if result["status"] != "completed" or not result.get("abc") or not total or total % 8:
        raise RuntimeError("Missing completion, score or stereo PCM")
    for field in ("audio_url", "master_audio_url", "score_abc_url", "metadata_url"):
        with httpx.stream(
            "GET", result[field], headers={"Range": "bytes=0-127"}, timeout=30
        ) as response:
            if response.status_code not in (200, 206) or not next(response.iter_bytes(), b""):
                raise RuntimeError("Unavailable artifact: " + field)
    print("Verified ABC, four artifacts and streamed seconds:", total / 384000)


if __name__ == "__main__":
    main()
