---
title: "Runpod's builder rejects Dockerfiles that contain a slash-star then star-slash"
author: Gemneye
date: 2026-12-16
branch: main
cost: { minutes: 180, tokens: 1629280 }
id: l-ee17a625
scope: repo
status: active
src: agent
touches:
  - Dockerfile
  - ".dockerignore"
  - ".github/workflows/ci.yml"
  - app.py
  - pyproject.toml
  - tests/test_bootstrap.py
  - worker/main.py
  - ".env.example"
  - README.md
  - THIRD_PARTY_NOTICES.md
---

## Decided
- Never let `/*` and a later `*/` both appear anywhere in `Dockerfile`. Runpod's GitHub builder treats them as a C-style block comment across lines and fails ~2 s after "Creating cache directory" with only "Build failed: Invalid Dockerfile configuration". `docker build --check` passes, so local linting will not catch it.
- Extract the pinned ACE source by unpacking the whole tarball into `/tmp/ace` and `mv`-ing `acemusic`, `uv.lock`, `pyproject.toml`, `LICENSE`, not with `tar --wildcards '*/acemusic/*'`.
- `tests/test_bootstrap.py::test_packaging` asserts `"*/" not in Dockerfile`.

## Tried and ruled out
- Copying uv from `ghcr.io/astral-sh/uv`, a module `CMD`, a missing root `/ping` file, `tini`, `**` in `.dockerignore`, `NVIDIA_VISIBLE_DEVICES`, endpoint registry/branch/Dockerfile-path settings, and transient builder outages. Each was changed or checked and the build still failed.

## Watch out
- The "cannot find /ping" warning when connecting a load-balancer repo is harmless; Qwen4-uncensored shows it too.
- Runpod reuses a previous build for an already-built commit, so a new endpoint on the same commit "fails instantly" without building. Push a new commit to get a real test.
- Find the trigger by bisecting with real pushes: a minimal Dockerfile, then halves of the real one. `rm -rf /var/lib/apt/lists/*` alone is fine because it has no closing `*/`.

In the code: `Dockerfile` lines 8-19, `tests/test_bootstrap.py`.
