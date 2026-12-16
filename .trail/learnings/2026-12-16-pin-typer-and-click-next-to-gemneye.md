---
title: "Pin typer and click next to the hf CLI, because newer typer no longer installs click"
author: Gemneye
date: 2026-12-16
branch: main
cost: { minutes: 14, tokens: 223421 }
id: l-bce59ae8
scope: repo
status: active
src: agent
touches:
  - ".dockerignore"
  - Dockerfile
  - README.md
  - docs/RUNPOD.md
  - tests/test_api.py
  - tests/test_bootstrap.py
  - tests/test_media.py
  - tests/test_runtime.py
  - worker/engine.py
---

## Decided
- The image's hf CLI venv pins `typer==0.24.0` and `click==8.5.1` next to `huggingface-hub==1.4.1`, and the build runs `hf version` so a broken CLI fails the build instead of the worker.
- Why: hf 1.4.1 depends on unpinned `typer-slim`, which now pulls `typer` 0.29.x. That typer dropped its `click` dependency, but hf imports `click` directly. Every `hf download` died with ModuleNotFoundError at startup. On Runpod this showed only as three "Downloading N missing files (attempt k)" lines within 6 s, because the CLI's stderr was discarded.
- `download()` now logs the last stderr line of a failed hf run, with URLs, the HF token and any `hf_...` string redacted, so the next failure names its cause.
## Watch out
- The models came from the Runpod managed cache, so only the cover repos (SheetSage2, MERT) tried to download. A broken hf only shows up on an empty volume.
- `initialize` logs a model-download failure right away. Leaving its thread pool still waits for the environment install, so `/ping` stays "initializing" until that finishes.
In the code: `Dockerfile` (hf venv), `worker/bootstrap.py` `download`/`redact`, `worker/main.py` `initialize`, `tests/test_bootstrap.py`.
