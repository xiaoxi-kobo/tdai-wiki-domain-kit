#!/usr/bin/env python3
"""xcompile.py — 编译事务的「启动器」（MCP 与 cron 共用）。

只做两件事：判全局锁忙不忙；拉起一个脱离当前进程的 xworker（编译在后台跑，调用方立刻返回 job_id）。
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wlib

BASE = Path(__file__).resolve().parent
WORKER = BASE / "xworker.py"
WORKER_LOG = BASE / "compile_tx_worker.log"


def lock_busy() -> bool:
    wlib._touch_dirs()
    fh = open(wlib.LOCK_FILE, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        fh.close()


def make_job(slug: str, trigger: str = "mcp", force: bool = False) -> str:
    wlib._touch_dirs()
    job_id = f"{slug}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid() % 1000:03d}"
    job = {
        "job_id": job_id,
        "domain": slug,
        "trigger": trigger,
        "forced": force,
        "status": "queued",
        "phase": "queued",
        "created_at": wlib.now_iso(),
    }
    p = wlib.JOBS_DIR / f"{job_id}.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    (wlib.STATE_DIR / f"last_job_{slug}.json").write_text(
        json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return job_id


def spawn(slug: str, trigger: str = "mcp", force: bool = False) -> dict:
    wlib.wid(slug)  # 校验域名
    wlib._touch_dirs()
    if lock_busy():
        return {"accepted": False, "reason": "busy", "note": "已有编译事务在跑（全局串行），稍后查 wiki_status"}
    job_id = make_job(slug, trigger, force)
    args = [sys.executable, str(WORKER), slug, "--job", job_id, "--trigger", trigger]
    if force:
        args.append("--force")
    lf = open(WORKER_LOG, "a", encoding="utf-8")
    proc = subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=lf, stderr=lf, start_new_session=True, cwd=str(BASE)
    )
    lf.close()
    return {"accepted": True, "job_id": job_id, "pid": proc.pid, "note": "编译事务已在后台启动；用 wiki_status 查进度/QA"}


def last_job(slug: str) -> dict | None:
    try:
        return json.loads((wlib.STATE_DIR / f"last_job_{slug}.json").read_text(encoding="utf-8"))
    except Exception:
        return None


def job_summary(job: dict | None) -> dict | None:
    """给 wiki_status 的精简视图（别把整份快照/QA 细节吐出去）。"""
    if not job:
        return None
    out = {
        "job_id": job.get("job_id"),
        "status": job.get("status"),
        "phase": job.get("phase"),
        "trigger": job.get("trigger"),
        "started_at": job.get("started_at") or job.get("created_at"),
        "finished_at": job.get("finished_at"),
        "error": (job.get("error") or "")[:300] or None,
    }
    if job.get("pending") is not None:
        out["pending"] = job.get("pending")[:10]
    qa = job.get("qa")
    if qa:
        out["diff"] = {"added": qa.get("n_added"), "modified": qa.get("n_modified"), "removed": qa.get("n_removed")}
        out["qa"] = {
            "pages": qa.get("after", {}).get("pages"),
            "links_unresolved_rate": qa.get("after", {}).get("links_unresolved_rate"),
            "dup_titles": len(qa.get("after", {}).get("dup_titles") or {}),
            "missing_fields": len(qa.get("after", {}).get("missing_fields") or []),
            "stubs": len(qa.get("after", {}).get("stubs") or []),
        }
        out["raw_referenced"] = qa.get("raw_referenced")
    if job.get("rollback"):
        out["rollback"] = job.get("rollback")
        out["rollback_reason"] = job.get("rollback_reason")
    if job.get("qa_warnings"):
        out["warnings"] = job.get("qa_warnings")[:10]
    return out
