#!/usr/bin/env bash
# Reproducible end-to-end finance disbursement demo.
# Starts the survey+finance service AND the standalone persistent mock channel
# as real subprocesses, enacts the lost-receipt correction story (deducted
# branch + void branch), restarts both processes and asserts every invariant.
# Uses only the Python 3 standard library; no network or pip install needed.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
export PYTHONPATH="$SCRIPT_DIR${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m service.finance_demo "$@"
