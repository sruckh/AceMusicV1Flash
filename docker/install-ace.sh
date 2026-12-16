#!/bin/sh
# Installs the pinned ACE Music runtime's Python dependencies (no model weights).
# uv stages every wheel before installing; keep that on the image disk, not /tmp.
set -eu
cd /opt/ace
export UV_CACHE_DIR=/opt/uv-cache UV_LINK_MODE=copy
unset UV_NO_CACHE
uv sync --python 3.12 --frozen --no-install-project --no-dev --extra pytorch
rm -rf /opt/uv-cache
