FROM python:3.12-slim-bookworm
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY worker/ worker/
COPY app.py .
ENV PORT=8000 PORT_HEALTH=8000 HEALTH_CHECK_PATH=/ping
EXPOSE 8000
CMD ["python", "-u", "/app/app.py"]
