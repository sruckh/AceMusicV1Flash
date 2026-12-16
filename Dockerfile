FROM python:3.12-slim-bookworm
RUN python -m pip install --no-cache-dir --only-binary=:all: uv==0.13.15
ENV UV_NO_CACHE=1 UV_HTTP_TIMEOUT=300 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PORT=8000 PORT_HEALTH=8000 HEALTH_CHECK_PATH=/ping HF_XET_HIGH_PERFORMANCE=1 HF_DOWNLOAD_WORKERS=16
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl ffmpeg libsndfile1 libgomp1 build-essential && rm -rf /var/lib/apt/lists/*

# The pinned ACE source and its locked PyTorch/vLLM environment run from the image's local
# disk. (From the network volume, imports were ~15x slower and the engine start took 13+ min.)
# The SheetSage2 environment, used only for covers, is installed on the volume at runtime.
ARG ACE_COMMIT=acf7d68013590a6d23de474d53e1537b7f7e8e32
WORKDIR /opt/ace
RUN curl -fsSL --retry 3 "https://codeload.github.com/ACE-Music/ACE-Music-V1-Flash/tar.gz/${ACE_COMMIT}" -o /tmp/ace.tar.gz \
 && mkdir /tmp/ace \
 && tar -xzf /tmp/ace.tar.gz -C /tmp/ace --strip-components=1 \
 && mv /tmp/ace/acemusic /tmp/ace/uv.lock /tmp/ace/pyproject.toml /tmp/ace/LICENSE . \
 && rm -rf /tmp/ace /tmp/ace.tar.gz \
 && test -f acemusic/data/warmup.json

# Installed like the YuE2 worker: plain pip into a venv, from ACE's lockfile exported to exact
# pins (--no-deps: the export already lists every dependency).
RUN uv export --frozen --no-dev --no-emit-project --no-hashes --extra pytorch --extra vllm \
      -o /tmp/ace-requirements.txt \
 && python -m venv /opt/ace/.venv \
 && /opt/ace/.venv/bin/pip install --no-cache-dir --no-deps -r /tmp/ace-requirements.txt \
 && rm /tmp/ace-requirements.txt \
 && /opt/ace/.venv/bin/python -c 'import torch, vllm, transformers'

WORKDIR /app
# Separate small CLI for model downloads: no dependence on either model environment.
# typer>=0.25 dropped its click dependency, which hf 1.4.1 imports directly; pin both.
RUN uv venv /opt/hf --python 3.12 \
 && uv pip install --python /opt/hf/bin/python huggingface-hub==1.4.1 hf-xet==1.2.0 \
    typer==0.24.0 click==8.5.1 \
 && ln -s /opt/hf/bin/hf /usr/local/bin/hf \
 && hf version
COPY requirements.txt requirements-cover.txt ./
RUN uv pip install --system -r requirements.txt
COPY worker/ worker/
COPY app.py .
RUN python -c 'import os, app; assert app.app and os.environ.get("ACE_COMMIT")'
EXPOSE 8000
CMD ["python", "-u", "/app/app.py"]
