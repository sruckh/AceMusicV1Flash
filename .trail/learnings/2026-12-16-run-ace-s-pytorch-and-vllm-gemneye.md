---
title: "Run ACE's PyTorch and vLLM environment from the image, not from the network volume"
author: Gemneye
date: 2026-12-16
branch: main
cost: { minutes: 113, tokens: 1235923 }
id: l-ee44f1c8
scope: repo
status: active
src: agent
touches:
  - ".env.example"
  - tests/test_bootstrap.py
  - tests/test_runtime.py
  - worker/engine.py
  - worker/main.py
  - worker/runtime.py
  - Dockerfile
  - worker/bootstrap.py
---

## Decided
- ACE's locked PyTorch/vLLM environment is installed in the image (`/opt/ace/.venv`, pip from `uv export --frozen`), like the YuE2 and MiniMax Music 3 workers. Only the SheetSage2 cover environment stays on the network volume.
- This reverses the learning "Keep PyTorch and vLLM out of the Runpod image". Measured on a 5090 worker: `import torch, vllm, transformers` took 91 s from the volume against 6.3 s from local disk. vLLM starts several more Python processes that each re-import PyTorch, so the language-model load took 810 s and longer. Moving vLLM's compile caches to the volume made it slower still.
- An OpenAI-compatible remote LLM cannot replace vLLM. ACE's LM is its own music-token model (custom `AceNativeFlashLoop2` architecture, registered into vLLM by a plugin, with custom sampling), and ACE has no remote backend.
## Watch out
- The Runpod GitHub build rejections that motivated the volume layout ("Invalid Dockerfile configuration") were never explained. YuE2 builds a PyTorch image the same way without trouble. If the build is rejected again, fall back to building with GitHub Actions and pushing to a registry.
- The volume folder `envs/<set>/ace` and `compile-cache` from the old layout are unused and can be deleted.
In the code: `Dockerfile`, `worker/runtime.py` `install_env`, `worker/engine.py` `ACE_PYTHON`.
