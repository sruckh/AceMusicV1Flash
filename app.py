"""Runpod Load Balancing entrypoint for the ACE Music V1 Flash worker.

The FastAPI app lives in worker/main.py. Runpod polls the health route below on
PORT_HEALTH (same as PORT, 8000): 204 while models load, 200 when ready, 503 on failure.
"""

from worker.main import app, serve

HEALTH_CHECK_PATH = "/ping"
assert any(getattr(route, "path", None) == HEALTH_CHECK_PATH for route in app.routes)

if __name__ == "__main__":
    serve()
