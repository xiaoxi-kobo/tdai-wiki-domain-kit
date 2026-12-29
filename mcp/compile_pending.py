#!/usr/bin/env python3
"""定时兜底编译（cron，每 30 分钟）：
1) 扫全部域，有 uploaded 的 raw 源 → 拉起脱离终端的 xchain.py（逐域走编译事务：快照→ingest→QA→失败回滚）。
   本脚本只负责「发现 + 拉起」，立刻返回（cron no_agent 120s 硬超时不等待长编译）。
2) 某域页数逼近 max_pages 时自动抬高 max_pages（AI 写文档带来的增长不该触发「该切了」告警）。

- 成功/无事发生：完全静默（no_agent 空 stdout 不投递），写日志到 compile_pending.log
- 出错（knowledge 服务异常/拉起失败）：stdout 输出 + exit 2（Hermes cron 会告警）
"""
from __future__ import annotations

import fcntl
import json
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import wlib  # noqa: E402

DOMAIN_MAP = wlib.DOMAIN_MAP
LOG = BASE / "compile_pending.log"
KNOW = wlib.KNOW
TEAM = wlib.TEAM
USER = wlib.USER


def log(msg: str) -> None:
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {msg}\n")


def save_map(doms: dict) -> None:
    tmp = DOMAIN_MAP.with_suffix(".tmp")
    tmp.write_text(json.dumps(doms, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(DOMAIN_MAP)


def main() -> int:
    doms = json.loads(DOMAIN_MAP.read_text(encoding="utf-8"))
    errors = []
    pending_domains = []
    caps_changed = False
    for slug, cfg in doms.items():
        wid = cfg["wiki_id"]
        try:
            detail = wlib.k("/wiki/get", {"wiki_id": wid}, timeout=30)
            status = detail.get("status")
            pages = int(detail.get("page_count") or 0)
            cap = int(cfg.get("max_pages") or 0)
            if pages and cap and pages > cap * 0.9:
                new_cap = max(cap + 10, round(pages * 1.35) + 5)
                cfg["max_pages"] = new_cap
                caps_changed = True
                log(f"{slug}: max_pages {cap}->{new_cap} (pages={pages})")
            raw = wlib.k("/wiki/raw/ls", {"wiki_id": wid}, timeout=30)
            pending = [s["filename"] for s in (raw.get("items") or []) if s.get("status") == "uploaded"]
            if not pending:
                continue
            if status != "ready":
                log(f"{slug}: pending={len(pending)} but status={status}, skip")
                continue
            pending_domains.append(f"{slug}({len(pending)})")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{slug}: {type(e).__name__}: {e}")
    if caps_changed:
        save_map(doms)

    if pending_domains:
        # 已有 chain 在跑（chain.lock 被占）就跳过，下轮再看
        chain_lock = wlib.STATE_DIR / "chain.lock"
        wlib.STATE_DIR.mkdir(parents=True, exist_ok=True)
        fh = open(chain_lock, "a+")
        busy = False
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh, fcntl.LOCK_UN)
        except BlockingIOError:
            busy = True
        finally:
            fh.close()
        if busy:
            log("chain already running, skip: " + ", ".join(pending_domains))
        else:
            lf = open(BASE / "compile_tx_worker.log", "a", encoding="utf-8")
            try:
                subprocess.Popen(
                    [sys.executable, str(BASE / "xchain.py")],
                    stdin=subprocess.DEVNULL,
                    stdout=lf,
                    stderr=lf,
                    start_new_session=True,
                    cwd=str(BASE),
                )
                log("spawned xchain for: " + ", ".join(pending_domains))
            except Exception as e:  # noqa: BLE001
                errors.append(f"spawn xchain failed: {type(e).__name__}: {e}")
            finally:
                lf.close()
    if errors:
        print("wiki 定时编译出错:\n" + "\n".join(errors))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
