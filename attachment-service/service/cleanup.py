"""One cleanup pass for the attachment store.

Usage:
    python -m service.cleanup --data-dir ./runs/demo

The cleanup decision is exactly the retention rule from the task:
* active preservation  -> keep the original for arbitrator review;
* currently public + authorized -> keep;
* everything else (withdrawn, corrected away from public, never authorized,
  or whose preservation has ended) -> remove bytes/chunks in this pass.

The command is a separate process on purpose: the demo runs it while the HTTP
server is (or has been) running, proving cross-process and post-restart
judgements.  The pass is idempotent and safe to rerun.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from .store import Store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one attachment retention cleanup pass")
    parser.add_argument("--data-dir", default=os.environ.get("SURVEY_DATA_DIR", "./data"))
    args = parser.parse_args(argv)

    store = Store(args.data_dir)
    report = store.cleanup_once()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
