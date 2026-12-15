# HTTP and WebSocket contract

For the trusted application backend only. Use `https://<endpoint-id>.api.runpod.ai` or `wss://<endpoint-id>.api.runpod.ai`. This is not the queue API. Never send the `{"input": ...}` Runpod queue envelope to HTTP routes. Send these headers on API calls and WebSocket upgrade:

```http
Authorization: Bearer <Runpod API key>
X-ACE-Key: <ACE_API_KEY>
X-ACE-Owner: <stable opaque application user ID>
```

Runpod authenticates the first header. The worker authenticates the backend with the second. The backend must derive the owner from the logged-in user, **not** an arbitrary browser header. A holder of the backend key is trusted to assert any owner. Owner IDs are 1–80 ASCII letters, digits, `_` or `-`. Job IDs have the same limits but must start with a letter or digit. Keep credentials, job metadata and signed URLs private. Do not connect from the browser directly.

## Operations

`GET /ping` only needs Runpod authentication. Wait for 200; retry 204 or capacity errors with bounded backoff. Authenticated discovery: `GET /v1/health`, `/v1/version`, `/v1/capabilities`.

Use JSON POST bodies with `request_id` for all operations below. Unknown fields and incompatible options are rejected. The client creates a unique ID per logical request. Within the retention window, an identical request returns the saved state rather than submitting a duplicate. Changing the payload under a used ID returns 409. Do not change a signed URL under the same ID. On a dropped response, check job status first.

| POST | Input in addition to request_id |
|---|---|
| `/v1/generate` | `caption`, optional `lyrics` or `instrumental:true`, optional `abc` and controls below |
| `/v1/cover` | `caption`, `source_audio`, optional `preserve`, lyrics or instrumental, generation controls |
| `/v1/score/generate` | `caption`, optional lyrics and controls; produces notation without audio |
| `/v1/score/transcribe` | `source_audio`, optional `preserve`; returns score and source duration, no generated audio |
| `/v1/score/validate` | `abc`; returns normalized complete bars and `trimmed` flag. Validates ACE usability, not every rule of ABC. Does not create a job. |
| `/v1/score/render` | `caption` and `abc`; optional lyrics and controls |
| `/v1/variations` | Same as generate plus `count` (2–8), parent ID max 76 characters. A supplied seed increments per variation. |
| `/v1/retake` | `source_id`, optional `seed`, and **one** of `seconds` or `abc_prefix`. Inherits source settings and keeps the original. |

Examples:

```json
{"request_id":"vocal-01","caption":"Bright folk rock, warm vocals","lyrics":"[Verse]\nThe morning train is rolling home","duration":60,"seed":42}
```
```json
{"request_id":"inst-01","caption":"Baroque strings and harpsichord","instrumental":true,"duration":90,"keyscale":"D major","timesignature":4,"bpm":110}
```
```json
{"request_id":"cover-01","caption":"Slow acoustic ballad","source_audio":"https://files.example.org/song.flac?signature=...","preserve":"melody_only","lyrics":"[Verse]\nA different song tonight"}
```
```json
{"request_id":"new-arrangement","caption":"Solo jazz piano","instrumental":true,"abc":"X:1\nM:4/4\nL:1/4\nQ:1/4=90\nK:C\nC D E F | G A B c |"}
```
```json
{"request_id":"retake-01","source_id":"vocal-01","seconds":20,"seed":43}
```

- Flash always plans with `abc=true` or follows supplied notation. The external `abc` field is a **string**, never a toggle. Up to 65,536 characters. `K:` and a complete bar are required. Use validate before rendering; an incomplete ending may be trimmed. Score retakes require an exact opening substring ending at an ACE-supported boundary. Audio retakes require a music cursor and round down to an 80 ms boundary.
- Empty lyrics produce an instrumental. Do not combine `instrumental:true` with nonempty lyrics. Caption and lyrics combined must fit 4096 characters. Preserving words in a cover requires supplying them; transcription produces musical notation, **not** original lyrics. `preserve` defaults to `melody_and_chords`, or use `melody_only`. Recordings must be signed HTTPS URLs on configured hosts, up to 64 MiB and 600 s; no redirects. For an existing score, use render instead of retranscribing. To change key or tempo of an existing score, edit the ABC itself.
- Optional `duration` and `max_duration` are seconds (0.08–600). Omit duration for automatic length, or source length for a cover. `seed` is an unsigned 32-bit integer. `bpm` 0.08–300; `keyscale` string; `timesignature` beats per bar. `streaming` defaults true and controls incremental engine rendering. REST returns JSON only.
- Advanced controls: `sampler` = `ab3`, `euler`, `euler16`, `euler50` or `midpoint`; `steps` 1–100; `cfg_scale` 1–20; `redo` 12/16/32; `score_batch` 4/8. Per-stage `sampling` example: `{"abc":{"temperature":0.7},"music":{"top_k":100,"top_p":0.95,"penalty":1.2,"window":50}}`. Stages are `plan`, `abc`, `music`. Omit fields for upstream defaults.

## Streaming and control

Open `/v1/stream`, then within 20 seconds send a JSON text message. The operation name is the HTTP suffix without `/v1/`, or `resume` with just an ID.

```json
{"op":"generate","input":{"request_id":"live-01","caption":"Orchestral sunrise","instrumental":true,"duration":120}}
```

Text events include `accepted`, `transcribing`, `generation_progress`, `plan`, `metadata`, `abc`, `abc_final`, `stage_end`, `first_pcm`, `audio`, `checkpoint_saved`, `restored`, `encoding`, `uploading`, `variation`, `result` and `error`. Not every event occurs on every request. Treat partial score updates as previews; the final result's `abc` is authoritative. Progress is stage-local (`stage`, `current`, `total`); `total` may be unknown. Never assume every text event is followed by audio.

For each `{"event":"audio","start":0,"end":48000,"sample_rate":48000}` read exactly `(end-start)*8` bytes across the following binary messages. The samples are interleaved little-endian float32 stereo at 48 kHz. The range is absolute, end exclusive. A resume begins after the saved prefix; retain previously played samples or seek to the reported cursor. A retake may begin its new audio at a nonzero offset. Live samples precede final mastering. Finish on `{"event":"result","result":{...}}`; handle `{"event":"error","code":...}` as an error. One command per connection, except control messages during execution:

```json
{"action":"pause"}
```

Use `pause`, `stop` (retain available audio), or `cancel` (no publication). During transcription controls take effect after the transcription step; during inference they are cooperative. A disconnected/slow stream requests a pause, not a guarantee against abrupt worker loss. Reconnect with `{"op":"resume","input":{"request_id":"live-01"}}` after checking status.

- `GET /v1/jobs/{id}` and `/result` return current state, with newly presigned URLs when available. `POST /v1/jobs/{id}/pause`, `/stop`, `/cancel` or `/resume` take no body. A `requested` response acknowledges a command only. Prefer in-stream control when connected.
- Normal result: `status: completed`, `engine: ace_music_v1_flash`, `mode`, `request_id`, `seed`, `duration`, `sample_rate`, `channels`, `delivery: s3`, `audio_url` (MP3), `master_audio_url` (FLAC), `score_abc_url`, `abc`, `metadata_url`, `checkpoint_available`. Score-only jobs omit audio. Partial stops may lack a completed score. Transcriptions have no resumable model state.
- Variations are sequential independent jobs named `<id>-v1`, `<id>-v2`, etc. There is no parent status record. Check each child. A `partial` result can be continued by resuming the paused child then repeating the original batch to skip completed children. Avoid reusing a child ID for another request.
- REST waits synchronously. The worker requests a pause at about 240 s of request time during generation to leave room before [Runpod's processing timeout](https://docs.runpod.io/serverless/load-balancing/overview). This is not a deadline guarantee for transcription, export, storage, or a stalled model. Prefer WebSockets for long operations. Do not assume an unlimited connection lifetime. Check status before retrying.
- `running`, `transcribing`, `publishing` are active. `paused`, `interrupted` and `failed` with a compatible snapshot can be resumed. `completed`, `stopped`, `cancelled` are terminal. A failure before the first snapshot requires a new ID. Captured job records expire; copy results to permanent application storage promptly.
- Handle 400/401 for identity, 404 for unavailable jobs, 409 for ownership conflicts or an invalid lifecycle transition, 413/422 for invalid inputs, 503 for initialization or a busy worker, and 500 for inference or delivery failure. Use backoff and the same ID for capacity retries. Check status after transport errors or ambiguous submission. Do not blindly resubmit under a new ID.
