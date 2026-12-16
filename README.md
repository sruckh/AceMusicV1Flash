# ACE Music V1 Flash · Runpod worker

Generate songs, instrumentals and covers with [ACE Music](https://acemusic.ai). Listen while Flash renders, then keep the **editable ABC score**, a **48 kHz stereo FLAC master** and an **MP3 playback copy**.

[First request](#first-request) · [Frontend handoff](#frontend-handoff) · [Inputs](#request-reference) · [Live playback](#live-playback) · [Recovery](#job-control-and-recovery) · [Deployment](docs/RUNPOD.md)

**One WebSocket request** from the application backend to `/v1/stream`:

```json
{
  "op": "generate",
  "input": {
    "request_id": "take-01",
    "caption": "Solo jazz piano",
    "instrumental": true,
    "duration": 30,
    "seed": 42
  }
}
```

The connection carries JSON progress events and binary audio. The final `result` contains the score and signed download links. For a non-live render, POST **only the inner object** to `/v1/generate`.

> This is a headless **Runpod Load Balancing Serverless** worker. It has no browser UI, Runpod job queue, `/run` envelope or public song library. The application owns those user-facing responsibilities. The offline tests exercise the protocol with a simulated engine; live GPU and deployment checks are separate.

## First request

Start with score validation. It exercises authentication, routing and the real Flash option parser without creating a song or uploading artifacts. It can still wake a billable GPU. Run it **from a trusted backend**, never browser code. Set the three environment variables referenced below in that backend's secret store or shell.

```sh
BASE="https://${RUNPOD_ENDPOINT_ID}.api.runpod.ai"

curl -fsS "$BASE/v1/score/validate" \
  -H "Authorization: Bearer $RUNPOD_API_KEY" \
  -H "X-ACE-Key: $ACE_API_KEY" \
  -H 'X-ACE-Owner: integration-test' \
  -H 'Content-Type: application/json' \
  --data-binary @- <<'JSON'
{
  "request_id": "check-01",
  "abc": "X:1\nM:4/4\nL:1/4\nQ:1/4=90\nK:C\nC D E F | G A B c |"
}
JSON
```

Expect `valid: true`, normalized `abc` and a `trimmed` boolean. Invalid notation returns an error, not necessarily `valid: false`. If `trimmed` is true, let the user compare the returned complete bars with their draft before rendering. There is no job record for this operation.

For a billable end-to-end check, [scripts/smoke.py](scripts/smoke.py) waits for readiness, requests a 30-second instrumental, counts PCM bytes and checks all four artifact URLs. It does not save the audio locally.

## Frontend handoff

For the developer or AI assistant adding **ACE Music V1 Flash** to `minmaxmusic3-web`: implement it as a third, independently configured engine. Leave the MiniMax Music v3 and YuE2 queue transports unchanged. Use `ace_music_v1_flash` as the worker's engine identifier. No cross-engine score conversion is required.

### Where each responsibility belongs

| Layer | Responsibilities |
|---|---|
| Browser | Edit lyrics and ABC, choose a mode, upload recordings to the app, play preview PCM, show progress and issue controls. Connect only to the app for generation. |
| Go backend | Authenticate the user, assign IDs, sign source URLs, hold the Runpod connection, relay events, persist jobs and results, enforce ownership and handle retries. |
| This worker | Validate inputs, run Flash and transcription, coordinate checkpoints, encode audio and publish private B2 objects. |

**Suggested wiring in the existing Go application** (paths below are in the frontend repository, not this one):

1. **Configuration and selection.** Offer Flash only when the server has its endpoint ID, Runpod credential and `ACE_API_KEY`. Save the engine on every job. Do not infer the engine from the currently selected form when reopening history.
2. **Transport.** Alongside `internal/runpod/runpod.go`, add a direct HTTP/WebSocket client. Do not call the queue client's `Submit`, `Status` or `Cancel` for Flash. Do not wait for a Runpod-generated job ID. The app supplies `request_id` up front.
3. **Scheduling.** In `internal/worker/worker.go`, persist the local claim and immutable outbound request before opening the stream. Keep the existing application's queue, concurrency limits and duplicate-submission protection. A worker accepts one active inference operation at a time.
4. **Persistence.** In `internal/store/store.go`, retain the owner, engine, request ID, requested mode, source/parent relationships, normalized result, actual seed, duration, ABC and separate master/playback references. Make result ingestion idempotent by owner and request ID. Do not rely on temporary URLs as permanent history.
5. **Forms and history.** Reuse the existing cover upload, lyric lookup, score editor and transposition features in `internal/server` and `internal/abc`. Keep Flash controls separate from YuE2's `cot` or MiniMax's `instructions`/`audio_dur`. Show a score editor without an audio player for notation-only jobs.

### Authentication and discovery

Use `https://<endpoint-id>.api.runpod.ai` for HTTP and `wss://<endpoint-id>.api.runpod.ai/v1/stream` for WebSockets. Send the following headers on every `/v1/` request, including the WebSocket upgrade:

| Header | Source |
|---|---|
| `Authorization: Bearer <key>` | Runpod API key held by the application backend. |
| `X-ACE-Key` | Shared worker secret `ACE_API_KEY`, at least 32 characters. This is **not** the Runpod key. |
| `X-ACE-Owner` | Stable, opaque ID derived from the authenticated application user. Match `^[a-zA-Z0-9_-]{1,80}$`. |

The worker trusts the authenticated backend to assert the owner. **Never forward a browser-supplied owner or allow arbitrary upstream URLs.** Strip client-supplied credentials, authenticate the browser's app connection and authorize every job lookup or control. Do not expose `HF_TOKEN`, B2 credentials or either API key to the browser. Do not log signed URLs, authorization headers, lyrics or private recordings.

| GET | How to use it |
|---|---|
| `/ping` | Runpod authentication only. `204` means warming up, `200` ready, `503` unhealthy. Check the exact code, not just `2xx`. |
| `/v1/health` | `ready` and `busy` for the responding worker. This does not reserve a GPU or describe all workers. |
| `/v1/capabilities` | Discover operations, maximum duration and variations, ABC policy, formats, PCM encoding, channels and sample rate. |
| `/v1/version` | Worker version, upstream engine commit, model-set ID and attribution. Useful in diagnostics. |

## Request reference

All creation routes use **POST** and a flat JSON body. For live operation, the WebSocket `op` is the path after `/v1/`, e.g. `score/render`. Every operation requires a client-generated `request_id` matching `^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$`. Use a fresh ID per intentional new take, not per network attempt.

| User action | Route | What to send besides `request_id` |
|---|---|---|
| Create song | `/v1/generate` | `caption`, `lyrics`, optional controls. |
| Create instrumental | `/v1/generate` | `caption`, `instrumental: true`; omit lyrics or send `""`. |
| Cover recording | `/v1/cover` | `caption`, `source_audio`, optional `preserve`, lyrics or instrumental, generation controls. |
| Transcribe recording | `/v1/score/transcribe` | `source_audio`, optional `preserve`. Returns ABC and source duration, not audio. |
| Compose score | `/v1/score/generate` | `caption`, optional lyrics and controls. No source or input ABC; returns notation without audio. |
| Check score | `/v1/score/validate` | `abc` string. Checks usable complete bars, not the entire ABC language. |
| Render score | `/v1/score/render` | `caption`, `abc`, optional lyrics and controls. Reuse this route after edits. |
| Create variations | `/v1/variations` | Generation fields plus `count` from 2 to 8. Parent ID at most 76 characters. |
| Regenerate ending | `/v1/retake` | New ID, `source_id`, exactly one of `seconds` or `abc_prefix`, optional `seed`. No other fields. |

### Form rules and limits

The schema is strict. Send native JSON numbers and booleans, not HTML form strings. Omit unset optional controls rather than sending empty strings, zero placeholders or fields belonging to other engines. Unknown keys are rejected. See [the input model and mode checks](worker/schema.py).

| Field | Contract |
|---|---|
| `caption`, `lyrics` | Combined maximum **4,096 characters**. Caption describes the sound. Lyrics may contain section tags and newlines. Empty lyrics mean instrumental; Flash does not write missing words for you. |
| `instrumental` | Default `false`. `true` conflicts with nonblank lyrics. Keep a user's hidden lyric draft locally but omit it from an instrumental submission. |
| `duration`, `max_duration` | Seconds, `0.08`–`600` inclusive. Omit duration for automatic length or the recording length on covers. `max_duration` caps it. Do not send `-1`. |
| `seed` | Integer `0`–`4294967295`. Omit for a random draw. Preserve a deliberate zero and save the returned seed. |
| `bpm`, `keyscale`, `timesignature` | BPM `0.08`–`300`; key text up to 40 characters, e.g. `D major`; beats per bar as an integer `1`–`32`, not `"4/4"`. |
| `abc` | Optional supplied notation, up to 65,536 characters. **Never a boolean.** The worker always enables score generation or follows a supplied score. No disable switch. |
| `streaming` | Boolean, default `true`. Enables incremental engine rendering. Only a WebSocket delivers live PCM; HTTP still returns one JSON response. |
| `source_audio` | Signed HTTPS URL, up to 8,192 characters. Only for cover/transcribe. Never send raw bytes, a local path, data URI or a score alongside the recording. |
| `preserve` | `melody_and_chords` (default) or `melody_only`. This affects transcription, not a voice or timbre lock. |

<details>
<summary><strong>Advanced sampling and rendering controls</strong></summary>

Prefer upstream defaults. Send only settings the user changed.

| Field | Values |
|---|---|
| `sampler` | `ab3`, `euler`, `euler50`, `euler16`, `midpoint` |
| `steps` | Integer 1–100 |
| `cfg_scale` | Number 1–20; not YuE2's cover strength presets |
| `redo` | 12, 16 or 32 |
| `score_batch` | 4 or 8 bars |
| `sampling` | Object keyed by `plan`, `abc` and/or `music`. Each stage allows `temperature` 0.05–2, integer `top_k` 1–1000, `top_p` 0.01–1, `penalty` 1–2 and integer `window` 0–100. |

```json
{
  "request_id": "song-02",
  "caption": "Acoustic folk duet with close harmonies",
  "lyrics": "[Verse]\nThe morning train is rolling home\n\n[Chorus]\nLeave a light on",
  "duration": 75,
  "sampling": {
    "abc": {"temperature": 0.7},
    "music": {"top_k": 100, "top_p": 0.95, "penalty": 1.2, "window": 50}
  }
}
```

</details>

### Covers and the score editor

**Direct cover:** upload to the application, issue a time-limited URL reachable by the worker, then POST to `/v1/cover`. The recording must be on an exact host listed in `SOURCE_HOSTS`, HTTPS port 443, without redirects. Limit input to 64 MiB and 0.08–600 seconds. Allow enough URL lifetime for cold start, admission and download. The worker gives the download 60 seconds.

```json
{
  "request_id": "cover-01",
  "caption": "Bossa nova trio with soft vocals",
  "source_audio": "https://files.example.org/signed/song.flac?signature=example",
  "preserve": "melody_only",
  "lyrics": "[Verse]\nNew words for an old melody"
}
```

The URL above is illustrative. SheetSage2 and MERT recover **music, not lyrics**. For “Keep original”, the app must supply confirmed lyrics from history, lookup or user entry. For instrumental covers, omit lyrics. Never silently convert a failed lyrics lookup into an instrumental job.

**Editable cover:** transcribe once → show the returned ABC → edit or transpose → validate → render under a new ID. Reuse an existing score directly when available. Change the notation itself to alter tempo, key or meter; a style prompt alone need not override a score. Preserve original line breaks and keep the draft separate from the accepted normalized score.

```json
{
  "request_id": "arrangement-01",
  "caption": "Piano and cello, slow and spacious",
  "instrumental": true,
  "abc": "X:1\nM:4/4\nL:1/4\nQ:1/4=90\nK:C\nC D E F | G A B c |"
}
```

## Live playback

Open **one worker WebSocket per operation**. Send the opening JSON text message within 20 seconds, using the envelope at the top of this page. The worker's incoming message limit is 512 KiB. Keep the Go reader running even if a browser tab is slow or disconnects. Use bounded playback buffering and decide explicitly whether a disconnected tab should pause its job or leave the backend consuming it.

| Text event | Client behavior |
|---|---|
| `accepted` | Associate `request_id` with the local job or current variation. This is not a Runpod queue ID. |
| `transcribing`, `plan`, `metadata`, `stage_end` | Show the current phase and optional metadata. Do not require a fixed event sequence. |
| `abc`, `abc_final` | Show a provisional score. Do not append every update blindly or overwrite an edited draft. The final result's `abc` is authoritative; an `abc_final` event is not guaranteed. |
| `generation_progress` | Display `stage` and `current / total` only when `total` is positive. Progress is per stage, can reset, and is not an overall percentage. |
| `first_pcm`, `audio` | Only `audio` announces the following binary frames. Use the absolute `start` and `end` offsets. |
| `checkpoint_saved`, `restored` | `samples` is the saved stereo-frame cursor. A periodic checkpoint is not a user pause. |
| `encoding`, `uploading` | Rendering is ending. Keep the job active until the response arrives. |
| `variation` | Save the child `result`, keyed by its own ID. Reset the playback cursor for each child. |
| `result` | Read `message.result`. Inspect `status` before treating it as complete. A validation result instead has `valid`, `abc`, `trimmed`. |
| `error` | Read `code` and `detail`. Reconcile with job status after ambiguous failures. An authentication failure can reject the upgrade before any JSON event. |

### Decode the binary frames

For `{"event":"audio","start":0,"end":48000,"sample_rate":48000}`, expect **384,000 bytes**, not one WebSocket message. Audio is raw interleaved little-endian float32, left then right, **8 bytes per stereo frame**. There is no WAV header. The worker currently splits ranges into messages of at most 192,000 bytes.

```text
on audio(start, end):
    require end >= start and no unfinished range
    cursor = start
    remaining = (end - start) * 8

on binary(bytes):
    require 0 < len(bytes) <= remaining and len(bytes) % 8 == 0
    decode stereo pairs at absolute frame cursor
    cursor += len(bytes) / 8
    remaining -= len(bytes)
```

Schedule audio against a 48 kHz timeline, not packet arrival time. Respect the browser's playback permission and output sample rate. Drop already-played overlap after recovery; if the stream jumps forward, seek or indicate a missing prefix. Resume does not replay saved audio. A retake can start at a nonzero frame. If a range is interrupted, discard the incomplete preview and reconcile the job. After publication, switch to the mastered MP3 for normal playback without starting a second player.

To control the active operation send **one** text message such as `{"action":"pause"}`. Supported actions are `pause`, `stop`, `cancel`. The current reader stops listening after the first recognized action. Wait for the result or poll status. Resume on a **new** connection:

```json
{"op":"resume","input":{"request_id":"take-01"}}
```

## Job control and recovery

HTTP generation waits for a response; it does not return a ticket for a detached task. The worker requests a safe pause during generation after about **240 seconds** for HTTP, or **3,600 seconds** for a WebSocket. These are cooperative application budgets, not guaranteed connection lifetimes. Transcription and publishing can take additional time. Prefer streaming for long requests. Check [Runpod's transport limits](https://docs.runpod.io/serverless/load-balancing/overview#timeouts-and-limits) before choosing proxy timeouts.

| Method and path | Semantics |
|---|---|
| `GET /v1/jobs/{id}` | Current durable state for this owner. Use after a page reload or dropped connection. |
| `GET /v1/jobs/{id}/result` | Same state, with freshly signed URLs when artifacts exist. Not a binary download. |
| `POST /v1/jobs/{id}/pause` | Request a safe checkpoint. Wait for `paused`. |
| `POST /v1/jobs/{id}/resume` | Restore compatible state and run synchronously. No replacement settings. |
| `POST /v1/jobs/{id}/stop` | Keep available partial output, including from a paused take. Not every partial result has playable audio or a complete score. |
| `POST /v1/jobs/{id}/cancel` | Abandon generation without publishing the take. Not a delete operation for prior artifacts. |

Control POSTs above take no body. `status: requested` acknowledges delivery of the command, **not** its completion. Controls are cooperative; during transcription they are checked after that step. Do not offer controls during publication.

### State to UI mapping

| Worker status | What the application should do |
|---|---|
| `transcribing`, `running`, `publishing` | Show the current phase. Use `stage` and `progress` only as supporting information. Do not start a duplicate. |
| `paused` | Offer resume if `checkpoint_available`; also allow stop or cancel. |
| `interrupted`, `failed` | Offer resume only with a compatible checkpoint. A completed snapshot can retry failed delivery without regenerating audio. Otherwise offer a new take with a new ID. |
| `completed` | Persist the result. Offer playback, download, score editing and eligible retakes. Do not resume a completed job. |
| `stopped` | Keep the partial result. Offer only actions backed by available artifacts. |
| `cancelled` | Terminal. Do not present a resume action. |
| `partial` | Variation batch only. Inspect each child; there is no parent job to poll. |

**After a timeout or disconnect:** query the original owner and ID first. A busy worker or a lost response is not proof of failure. Keep a stable copy of the original request, including the exact signed source URL, while needed for recovery. Repeating the same operation and input returns saved state when available; a live lock or changed payload can return `409`. Do not auto-retry a changed request under the same ID. A new ID can incur a second billable generation. Do not assume idempotency survives record expiry.

| Error | Response policy |
|---|---|
| `400`, `401`, `403` | Check owner, application secret or Runpod authorization. Do not retry with browser credentials. |
| `404` | Verify owner, child ID and retention window. On ambiguous submission allow a bounded reconciliation interval before offering a retry. |
| `409` | Check current state, ID collision, checkpoint compatibility or another worker's lease. |
| `413`, `422` | Correct recording size, URL, notation or fields. Show `detail` and optional `fields` paths. |
| `503`, cold-start errors | Bounded backoff with jitter. Poll `/ping` until 200; readiness does not guarantee free capacity. |
| `500`, gateway failure, socket close without `result` | Query the job and recover from its latest snapshot if possible. Never treat a closed socket as success. |

### Variations and retakes

- **Variations:** POST `/v1/variations` with generation inputs and `count`. A parent `mix` with count 3 produces `mix-v1`, `mix-v2`, `mix-v3` sequentially. A supplied seed increments modulo 2³². The response is `{status, variations: [...]}`. Persist each child independently. To continue a paused batch, resume its paused child, then repeat the unchanged batch to reuse finished children. Avoid child ID collisions. Failed or cancelled children are not overwritten by a retry.
- **Audio retake:** POST `/v1/retake` with `{"request_id":"take-02","source_id":"take-01","seconds":12,"seed":43}`. Use an eligible source with a music cursor. The cut rounds down to an 80 ms boundary within committed audio.
- **Score retake:** replace `seconds` with `abc_prefix`, an exact opening substring of the original score ending on a supported boundary. For arbitrary edits use `score/render` instead. Retakes require a compatible checkpoint from the same owner in `completed`, `paused` or `stopped` state. They keep the original and inherit its options. Send no form defaults with a retake.

## Results and storage

Illustrative **HTTP result** with shortened URLs. A WebSocket wraps this object in `{"event":"result","result":…}`. Fields depend on the operation and stage.

```json
{
  "request_id": "take-01",
  "engine": "ace_music_v1_flash",
  "mode": "generate",
  "status": "completed",
  "seed": 42,
  "duration": 30.0,
  "sample_rate": 48000,
  "channels": 2,
  "checkpoint_available": true,
  "delivery": "s3",
  "audio_url": "https://storage.example/playback.mp3?signature=...",
  "master_audio_url": "https://storage.example/master.flac?signature=...",
  "score_abc_url": "https://storage.example/score.abc?signature=...",
  "metadata_url": "https://storage.example/metadata.json?signature=...",
  "abc": "X:1\nK:C\nC D E F |"
}
```

Use `request_id`, not a presigned URL, as the durable identifier. `updated` is Unix time in **seconds**, potentially fractional. Treat `metadata`, `stage`, `progress`, `seed`, `duration`, `abc` and all URLs as optional when parsing intermediate or score-only results. A score transcription has no resumable model cursor. A resumed job retains its original mode; variation children use `generate`.

1. Save the inline ABC as text, falling back to `score_abc_url` when available. Render user and model text safely, never as trusted HTML. Keep `metadata_url` separately; the metadata object does not replace the score.
2. Ingest `audio_url` as **MP3** and `master_audio_url` as **FLAC**. Do not label either as WAV or expect base64. Make an app-owned copy for permanent history and preserve a usable score even if one download fails.
3. Download signed B2 objects without the worker authorization headers. Keep query strings intact. URLs default to 24 hours; request fresh ones through the result route. Job records and snapshots default to seven days of retention after update. B2 object lifecycle is independent. A saved FLAC or ABC alone cannot resume a model checkpoint.

## Deployment and model cache

Use the [Runpod setup guide](docs/RUNPOD.md) and [environment template](.env.example). Target one RTX 4090 24 GB or larger NVIDIA GPU per worker. Set `PORT` and `PORT_HEALTH` to `8000` and expose HTTP 8000. Start with **one maximum worker** until cross-host locks and atomic rename have been verified on the shared volume. Do not assume sticky routing.

- **Build:** connect GitHub `main` and the root [Dockerfile](Dockerfile) to Runpod's Load Balancer builder. The [CI workflow](.github/workflows/ci.yml) checks pull requests and pushes. Set the repository variable `RUNPOD_AUTO_RELEASE=true` only if the integration requires releases rather than pushes. No model weights or secrets belong in the image or Git.
- **Cold start:** configure `ACE-Music/ACE-Music-V1-Flash` as the managed model. Attach a private writable network volume at `/runpod-volume` even with managed caching. The worker checks for the pinned Flash snapshot first and bootstraps missing BF16 files plus SheetSage2 and MERT on the volume. It uses `HF_TOKEN`, `hf download`, `HF_DOWNLOAD_WORKERS=16` and `HF_XET_HIGH_PERFORMANCE=1` by default. A verified `bootstrap.complete.json` marks installation, not GPU readiness.
- **Python environments on the volume:** the image holds only the API, the pinned ACE source and system tools. On first start the worker installs ACE's PyTorch/vLLM environment (from ACE's exact `uv.lock`, ~10 GB) and the separate SheetSage2 environment (~5 GB) into `/runpod-volume/acemusic-v1-flash/envs/<version>/`, in parallel with the model downloads, and writes `runtime.complete.json`. Later starts skip the install. The version folder changes when the ACE lockfile or `requirements-cover.txt` changes. Install output goes to `install.log` in that folder. Plan for a several-minute first cold start on an empty volume.
- **Runtime:** one FastAPI process talks to the pinned [Flash Python executor](https://github.com/ACE-Music/ACE-Music-V1-Flash/blob/acf7d68013590a6d23de474d53e1537b7f7e8e32/docs/ENGINE_PROTOCOL.md) over JSON Lines. It periodically pauses at a safe point, snapshots matching PCM and model state, and continues. The default checkpoint interval is 90 seconds of wall time, not song length. A crash can lose work since the last snapshot.
- **Access:** set worker-side `ACE_API_KEY`, `SOURCE_HOSTS`, `HF_TOKEN` and the scoped B2 settings in Runpod. The calling application needs the endpoint ID, Runpod API key and `ACE_API_KEY`, not model or storage credentials for inference.

## Verification and handoff checklist

Run the offline suite on Linux with Python 3.12 or 3.13. No GPU, model download or live credentials are required. FFmpeg and ffprobe enable the synthetic audio conversion test. Do not install weights or build the GPU image on the development VPS.

```sh
uv venv --python 3.12 .venv
uv pip install -r requirements-dev.txt
.venv/bin/ruff check worker tests scripts
.venv/bin/mypy worker tests scripts
.venv/bin/python -m pytest -q
```

**Before merging the frontend integration**, verify these behaviors with mocked responses and then repeat the critical paths on a deployed endpoint:

- [ ] Without Flash configuration, MiniMax and YuE2 still use their existing transports. No worker secrets appear in browser traffic.
- [ ] A sung request, instrumental and score-only request produce distinct correct controls. Seed zero and multiline notation survive a round trip.
- [ ] Covers work with confirmed lyrics, replacement lyrics and no vocals. Reject an expired or disallowed URL without leaking it into logs.
- [ ] Playback handles split binary ranges, unknown progress totals, a missing `abc_final`, a nonzero resume offset and the transition to mastered MP3.
- [ ] An interrupted stream, duplicate submit, busy worker and failed upload do not cause duplicate renders. A different owner cannot fetch or control the job.
- [ ] Pause, resume, stop, cancel, both retake modes, a partial batch and expired signed links have explicit UI outcomes. History survives worker record expiry.

**Source of truth:** [routes and WebSocket](worker/main.py) · [request schema](worker/schema.py) · [generation and events](worker/service.py) · [jobs and recovery](worker/jobs.py) · [audio and B2](worker/media.py) · [model lock](worker/models.lock) · [contract tests](tests/test_api.py) · [short API reference](docs/API.md).

## Licensing and attribution

This is an independent integration of [ACE Music](https://acemusic.ai). The source, Flash weights and transcription models have different terms. A small audience is not automatically exempt from hosted-service licensing. Review [third-party notices](THIRD_PARTY_NOTICES.md) before sharing access. Where required, display the visible linked text **[ACE Music](https://acemusic.ai)** on creation and playback screens and in credits. Keep the operator's terms, reporting process and permissions for source recordings in place.
