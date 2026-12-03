"""Seed a small, deterministic local environment for manual exploration.

    python -m service.bootstrap --data-dir ./data

Creates one survey and the demo actors with fixed tokens, and writes
``bootstrap-tokens.json`` into the data directory.  This is only a local
development convenience; the end-to-end demo creates its own actors through
the admin API.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .store import Store

SEED_ACTORS = [
    ("agent-01", "agent", "访谈代理 甲", "demo-token-agent-01"),
    ("agent-02", "agent", "访谈代理 乙", "demo-token-agent-02"),
    ("resp-01", "respondent", "受访者 一", "demo-token-resp-01"),
    ("resp-02", "respondent", "受访者 二", "demo-token-resp-02"),
    ("resp-03", "respondent", "受访者 三", "demo-token-resp-03"),
    ("arb-01", "arbitrator", "争议仲裁员 林", "demo-token-arb-01"),
    ("staff-01", "staff", "对外工作人员 周", "demo-token-staff-01"),
    ("fin-01", "finance", "财务人员 钱会计", "demo-token-fin-01"),
    ("sched-01", "scheduler", "排班调度员 郑调度", "demo-token-sched-01"),
]


def seed(data_dir: str) -> dict:
    store = Store(data_dir)
    tokens = {}
    for actor_id, role, name, token in SEED_ACTORS:
        existing = store.get_actor(actor_id)
        if existing is None:
            created = store.create_actor(role, name, actor_id=actor_id, token=token)
            tokens[actor_id] = created["token"]
        else:
            tokens[actor_id] = token
    if store.get_survey("survey-demo") is None:
        store.create_survey("社区调查（演示）", survey_id="survey-demo")
    out = Path(data_dir) / "bootstrap-tokens.json"
    out.write_text(json.dumps({"admin_token": os.environ.get("SURVEY_ADMIN_TOKEN",
                                                               "admin-dev-token"),
                               "actors": tokens,
                               "survey_id": "survey-demo"}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    return {"data_dir": str(Path(data_dir).resolve()), "tokens_file": str(out),
            "actors": list(tokens)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed deterministic demo actors")
    parser.add_argument("--data-dir", default=os.environ.get("SURVEY_DATA_DIR", "./data"))
    args = parser.parse_args()
    print(json.dumps(seed(args.data_dir), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
