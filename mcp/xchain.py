#!/usr/bin/env python3
"""xchain.py — cron 兜底用：把当前所有有 uploaded 源的域按顺序各跑一次编译事务。

由 compile_pending.py 脱离终端拉起（不占 cron 120s）。同一时刻只允许一个 chain（chain.lock）；
每个域仍走 xworker 的全局编译锁，遇忙跳过。
"""
from __future__ import annotations

import fcntl
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wlib
import xcompile
import xworker

CHAIN_LOCK = wlib.STATE_DIR / "chain.lock"


def main() -> int:
    wlib._touch_dirs()
    fh = open(CHAIN_LOCK, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0  # 已有一个 chain 在跑
    try:
        for slug, cfg in wlib.domains().items():
            try:
                raw = wlib.k("/wiki/raw/ls", {"wiki_id": cfg["wiki_id"]}, timeout=30)
                pending = [s["filename"] for s in (raw.get("items") or []) if s.get("status") == "uploaded"]
                if not pending:
                    continue
                d = wlib.k("/wiki/get", {"wiki_id": cfg["wiki_id"]}, timeout=30)
                if d.get("status") != "ready":
                    continue
                job_id = xcompile.make_job(slug, "cron")
                wlib.log(f"[chain] {slug}: pending={len(pending)} -> job {job_id}")
                xworker.run(slug, job_id, "cron")
            except Exception as e:  # noqa: BLE001
                wlib.log(f"[chain] {slug}: {type(e).__name__}: {e}")
        return 0
    finally:
        fh.close()


if __name__ == "__main__":
    raise SystemExit(main())
