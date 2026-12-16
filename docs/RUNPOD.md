# Runpod deployment and recovery

## Build from GitHub

1. Publish the project to a GitHub repository when ready. Keep `.env`, caches, models, uploads and credentials out of Git. Connect Runpod to the repository, select `main`, root `Dockerfile`, and **Load Balancer**, not Queue. The build uses a public Python 3.12 base, the pinned ACE source tree and its frozen `pytorch` + `vllm` dependencies. SheetSage2 has a separate 3.11 environment; the `hf` CLI has its own environment. No secrets or GPU should be needed at build time. Check the builder's 30-minute Docker step and image size limits on first deployment.
   The image deliberately contains no PyTorch, vLLM or SheetSage2 packages. Every GitHub build that installed ~5 GB of CUDA wheels in the image was rejected before Docker started ("Invalid Dockerfile configuration", with no build output). `worker/runtime.py` installs those environments on the network volume at first start instead; see the cache lifecycle below.
2. The [GitHub integration guide](https://docs.runpod.io/serverless/workers/github-integration) describes updates via GitHub releases. If your endpoint already rebuilds from pushes, leave `RUNPOD_AUTO_RELEASE` unset. Otherwise set the GitHub **repository variable** `RUNPOD_AUTO_RELEASE=true` to let `.github/workflows/ci.yml` create a release for the current `main` SHA after tests pass. The release job requires `contents: write`. CI never builds or pushes a registry image itself. Verify a test release triggers Runpod before relying on it.
3. Select a single dedicated RTX 4090 24 GB or larger compatible NVIDIA GPU per worker. Require a driver compatible with the pinned upstream CUDA wheels. Start with 0 active, **1 maximum** until shared lock behavior has been verified, then 2 maximum if desired. Start with 60 seconds idle. Set an adequate startup budget for first boot. No GPU benchmarks are implied.
4. Configure the Runpod **Model** field as `ACE-Music/ACE-Music-V1-Flash`. Attach a private writable network volume, initially 100 GB, at `/runpod-volume`. Use one volume in one datacenter for all workers serving these jobs. Do not attach separate volume replicas without a consistent lock and data layer. Both managed-cache and volume-only configurations require writable job storage. If managed caching and network volume mounting conflict on your endpoint, use volume-only mode by clearing Model. Do not replace `/runpod-volume/huggingface-cache` with a symlink to the application folder.
5. Expose HTTP **8000**. Set `PORT=8000`, `PORT_HEALTH=8000`, health path `/ping`. Use the image's entrypoint, no command override. Port and health port must agree. A 204 means initializing; 200 means the executor finished warmup; 503 means failed/unhealthy. A healthy worker may be busy; inference returns 503 instead of adding a queue.
6. Set the variables below as runtime configuration. Verify the [license requirements](../THIRD_PARTY_NOTICES.md) before sharing access. Start with a single controlled test.

## Configuration

See [`.env.example`](../.env.example). Use Runpod secrets for sensitive values. **Never** place a token in a GitHub build argument, Docker layer, request payload or URL.

| Variable | Meaning |
|---|---|
| `ACE_API_KEY` | Required strong random secret (at least 32 characters) shared only with your trusted application backend. Not the Runpod key. |
| `HF_TOKEN` | Hugging Face read token with access to all three repos. Required for worker-side cache misses, including cover models. A Runpod cache credential does not automatically populate this variable. |
| `HF_DOWNLOAD_WORKERS` | Parallel file workers per `hf download`, default 16, range 1–64. Up to two different repos download concurrently. |
| `HF_XET_HIGH_PERFORMANCE` | `1` by default. Enables concurrent Xet transfers. Reduce workers and use `0` if network storage saturates or CPU usage is excessive. |
| `VERIFY_ALL_WEIGHTS` | `1` rehashes large weight files on every start; default `0` trusts size for pinned managed weights and previously verified files larger than 64 MB. |
| `VOLUME_ROOT` | Existing mount point; defaults to `/runpod-volume`. The worker fails rather than silently treating local ephemeral storage as persistent. |
| `COVER_DEVICE` | `auto` uses CPU when less than 7500 MiB GPU memory is free; `cpu` forces CPU. `cuda` requests GPU via the upstream device auto-selector. Benchmark on the selected GPU. |
| `SOURCE_HOSTS` | Comma-separated trusted exact hostnames for HTTPS audio downloads. No scheme, paths, wildcards, redirects or nonstandard ports. Empty denies imports. Include the frontend's signed recording host and any required B2 download host. Never allow untrusted DNS or internal endpoints. |
| `B2_ENDPOINT_URL`, `B2_REGION`, `B2_BUCKET` | Private S3-compatible Backblaze bucket; use the bucket's actual HTTPS endpoint and region. |
| `B2_KEY_ID`, `B2_APP_KEY` | Scoped B2 application key ID and secret for writing and reading inference artifacts. Do not reuse backup credentials. |
| `B2_PREFIX`, `B2_URL_TTL_SECONDS` | Default `acemusic-v1-flash`, 86400 seconds; signed URL range 60–604800. |
| `CHECKPOINT_SECONDS` | Request a safe pause, snapshot and automatic restart every 90 seconds by default, minimum 30. This is wall-clock compute time, not musical time. |
| `RETENTION_DAYS` | Job metadata and checkpoints are retained for 7 days by default, minimum 1. Cleanup runs on boot and hourly while running. Configure B2 lifecycle separately, including old file versions and failed multipart uploads. |

## Cache lifecycle

Python environments: `acemusic-v1-flash/envs/<env-set>/ace` and `/cover`, plus `python/` (uv-managed 3.11) on the volume. A POSIX lock serializes installs; `runtime.complete.json` is written only after both environments import. Delete the `envs/<env-set>` folder to force a reinstall.


[Runpod managed caching](https://docs.runpod.io/serverless/endpoints/model-caching) supports one selected model repo and may pull all quantizations. We look up `huggingface-cache/hub/models--ACE-Music--ACE-Music-V1-Flash/snapshots/<pinned-sha>` without modifying it. An incompatible or missing snapshot causes a fallback to the pinned BF16 LM, loop, DiT, tokenizer and decoder files only. No MLX/quantized variants or optional drafter are required. The cover repositories are `m-a-p/SheetSage2` and `m-a-p/MERT-v2-FullSong`.

The application uses `acemusic-v1-flash/models/<model-set>/` on the volume. A POSIX advisory lock serializes bootstrap across workers and releases on process exit. The `hf` CLI reads `HF_TOKEN` from its environment. Each invocation passes a locked revision, explicit file list, `--local-dir` and `--max-workers`. Retain `.cache/huggingface` within the local directories for retries. Failed downloads retry up to three times. New downloads are checked against Git blob hashes or LFS SHA256 digests and exact sizes. Only after every repository passes is `bootstrap.complete.json` atomically replaced. The marker indicates verified files, **not** GPU readiness. A crash before publication forces revalidation. To repair same-size damage enable `VERIFY_ALL_WEIGHTS=1` and restart. Change `worker/models.lock` only after checking compatibility, including the Python code shipped by SheetSage2. Use a trusted volume: this code is loaded by Transformers. A different lock changes the model-set namespace; old model directories are not automatically pruned.

## First deployment and troubleshooting

- Watch `/ping` and logs. First check volume mount, driver, `HF_TOKEN`, storage space and reachability of Hugging Face/Xet. The worker only logs repository and attempt count, not signed download URLs. Inference processes run with Hub offline mode and do not receive storage or API credentials.
- Once explicitly ready for a **billable** test, set `RUNPOD_ENDPOINT_ID`, `RUNPOD_API_KEY` and `ACE_API_KEY` on a trusted client with the API requirements installed. Run `python scripts/smoke.py`. It requests one 30-second instrumental, checks streamed PCM, ABC and four signed objects. It does not save audio locally. Next test sung lyrics, one real cover, melody-only, manual ABC, score-only, pause/resume, retakes and a full 600-second generation. Measure time to first audio, GPU use, WebSocket lifetime, recovery and upload duration.
- Verify a second cold worker reuses the model set. Before enabling multi-worker production, verify that simultaneous processes on **different hosts** cannot acquire the same nonblocking `flock` on the volume, atomic rename is visible to peers, and the same owner/request ID cannot run twice. Without these guarantees keep maximum workers at one. Simulate worker loss after a `checkpoint_saved` event and resume from a new container. Until a checkpoint exists, interrupted work has to be restarted with a new ID.
- If a signed URL expired, `GET /v1/jobs/{id}/result` generates fresh URLs while the job record exists. If B2 publication fails after complete inference, fix B2 and resume that ID to retry export without another render. An incompatible checkpoint requires the previous runtime and model pins or a new generation. Inspect endpoint logs for warmup, executor, timeouts, and storage errors. Never paste signed URLs or secrets into logs or bug reports.
