FROM python:3.12-slim-bookworm
RUN python -m pip install --no-cache-dir --only-binary=:all: uv==0.13.15
ENV UV_NO_CACHE=1 UV_HTTP_TIMEOUT=300 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    NVIDIA_VISIBLE_DEVICES=all NVIDIA_DRIVER_CAPABILITIES=compute,utility \
    PORT=8000 PORT_HEALTH=8000 HF_XET_HIGH_PERFORMANCE=1 HF_DOWNLOAD_WORKERS=16
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl ffmpeg libsndfile1 libgomp1 build-essential tini && rm -rf /var/lib/apt/lists/*

# The upstream engine runs from its source tree (including warmup data), not the desktop app.
ARG ACE_COMMIT=acf7d68013590a6d23de474d53e1537b7f7e8e32
WORKDIR /opt/ace
RUN curl -fsSL --retry 3 "https://codeload.github.com/ACE-Music/ACE-Music-V1-Flash/tar.gz/${ACE_COMMIT}" -o /tmp/ace.tar.gz \
 && tar -xzf /tmp/ace.tar.gz --strip-components=1 --wildcards '*/acemusic/*' '*/uv.lock' '*/pyproject.toml' '*/LICENSE' \
 && rm /tmp/ace.tar.gz \
 && uv sync --python 3.12 --frozen --no-install-project --no-dev --extra pytorch --extra vllm \
 && test -f acemusic/data/warmup.json

WORKDIR /app
COPY requirements-cover.txt .
RUN uv venv /opt/cover --python 3.11 \
 && uv pip install --python /opt/cover/bin/python -r requirements-cover.txt
# Separate CLI: no dependence on the Hub version installed with either model.
RUN uv venv /opt/hf --python 3.12 \
 && uv pip install --python /opt/hf/bin/python huggingface-hub==1.4.1 hf-xet==1.2.0 \
 && ln -s /opt/hf/bin/hf /usr/local/bin/hf
COPY requirements.txt .
RUN uv pip install --system -r requirements.txt
COPY worker/ worker/
RUN python -c 'import os, worker.main; assert worker.main.ACE_COMMIT == os.environ["ACE_COMMIT"]'
EXPOSE 8000
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "worker.main"]
