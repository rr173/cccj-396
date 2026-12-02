#!/usr/bin/env bash
# Reproducible end-to-end demo for privacy-reviewed ballot publication.
# Uses only the Python 3 standard library; no network or pip install needed.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
export PYTHONPATH="$SCRIPT_DIR${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m service.ballot_demo "$@"
