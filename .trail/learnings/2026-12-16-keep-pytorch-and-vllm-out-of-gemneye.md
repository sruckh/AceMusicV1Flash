---
title: Keep PyTorch and vLLM out of the Runpod image; install them on the network volume
author: Gemneye
date: 2026-12-16
branch: main
cost: { minutes: 53, tokens: 1522294 }
id: l-ebf79b3f
scope: repo
status: active
replaces: l-ee17a625
src: agent
touches:
  - ".dockerignore"
  - Dockerfile
  - tests/test_bootstrap.py
  - worker/runtime.py
  - worker/engine.py
  - worker/media.py
  - worker/service.py
  - worker/main.py
  - tests/test_runtime.py
---

## Decided
- The `Dockerfile` installs no PyTorch, vLLM or SheetSage2 packages. `worker/runtime.py` installs ACE's environment (`uv sync --frozen --extra pytorch --extra vllm`, `UV_PROJECT_ENVIRONMENT` on the volume) and the SheetSage2 3.11 env on `/runpod-volume/acemusic-v1-flash/envs/<env-set>/`, guarded by the runtime lock and `runtime.complete.json`, in parallel with model downloads.
- Why: every Runpod GitHub build whose image ran `uv sync` with the PyTorch extra (~5 GB of CUDA wheels) failed with "Invalid Dockerfile configuration" about 2 s after "Creating cache directory", before "Build using docker", with no Docker output. Builds without it passed. The same `uv sync` succeeds on GitHub Actions in the same base image, so the command and lockfile are fine; Runpod's exact rule is not documented.
## Tried and ruled out
- The earlier learning blaming a `/*` … `*/` pair was wrong: the full file without it still failed.
- Also ruled out by real builds: `COPY --from` ghcr uv, module `CMD`/missing root `/ping`, `tini`, `.dockerignore` `**`, `NVIDIA_VISIBLE_DEVICES`, `vllm` extra alone, `uv sync` text (moving it into a script still failed), `/tmp` space (`UV_CACHE_DIR` on image disk still failed), lockfile format, transient outages.
## Watch out
- Successful builds log "Build using docker" ~4 s after "Creating cache directory"; failures stop there. Use that to tell a pre-build rejection from a Docker failure.
- Runpod reuses a commit's previous build result; push a new commit to test. Bisect with real pushes (minimal Dockerfile, then halves).
In the code: `Dockerfile`, `worker/runtime.py`, `worker/main.py` `initialize`, `tests/test_runtime.py`, `tests/test_bootstrap.py::test_packaging`.
