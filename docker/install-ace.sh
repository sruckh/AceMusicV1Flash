#!/bin/sh
# Installs the pinned ACE Music runtime's Python dependencies (no model weights).
set -eu
cd /opt/ace
uv sync --python 3.12 --frozen --no-install-project --no-dev --extra pytorch
