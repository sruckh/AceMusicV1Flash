FROM python:3.12-slim-bookworm
RUN python -m pip install --no-cache-dir --only-binary=:all: uv==0.13.15
ENV UV_NO_CACHE=1 UV_HTTP_TIMEOUT=300 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PORT=8000 PORT_HEALTH=8000 HEALTH_CHECK_PATH=/ping HF_XET_HIGH_PERFORMANCE=1 HF_DOWNLOAD_WORKERS=16
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl ffmpeg libsndfile1 libgomp1 build-essential && rm -rf /var/lib/apt/lists/*

# The upstream engine runs from its source tree (including warmup data), not the desktop app.
ARG ACE_COMMIT=acf7d68013590a6d23de474d53e1537b7f7e8e32
WORKDIR /opt/ace
RUN echo "bisect test 3"

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY worker/ worker/
COPY app.py .
EXPOSE 8000
CMD ["python", "-u", "/app/app.py"]
