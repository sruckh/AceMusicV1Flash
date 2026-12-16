FROM python:3.12-slim-bookworm
RUN python -m pip install --no-cache-dir --only-binary=:all: uv==0.13.15
ENV UV_NO_CACHE=1 UV_HTTP_TIMEOUT=300 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PORT=8000 PORT_HEALTH=8000 HEALTH_CHECK_PATH=/ping HF_XET_HIGH_PERFORMANCE=1 HF_DOWNLOAD_WORKERS=16
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl ffmpeg libsndfile1 libgomp1 build-essential && rm -rf /var/lib/apt/lists/*

# The upstream engine runs from its source tree (including warmup data), not the desktop app.
ARG ACE_COMMIT=acf7d68013590a6d23de474d53e1537b7f7e8e32
WORKDIR /opt/ace
RUN curl -fsSL --retry 3 "https://codeload.github.com/ACE-Music/ACE-Music-V1-Flash/tar.gz/${ACE_COMMIT}" -o /tmp/ace.tar.gz \
 && mkdir /tmp/ace \
 && tar -xzf /tmp/ace.tar.gz -C /tmp/ace --strip-components=1 \
 && mv /tmp/ace/acemusic /tmp/ace/uv.lock /tmp/ace/pyproject.toml /tmp/ace/LICENSE . \
 && rm -rf /tmp/ace /tmp/ace.tar.gz \
 && uv sync --python 3.12 --frozen --no-install-project --no-dev --extra pytorch \
 && test -f acemusic/data/warmup.json

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY worker/ worker/
COPY app.py .
EXPOSE 8000
CMD ["python", "-u", "/app/app.py"]
