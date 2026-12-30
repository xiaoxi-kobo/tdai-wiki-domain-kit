#!/usr/bin/env python3
"""xworker.py — 「一次写入 = 一次编译事务」的执行体（单域串行）。

事务：全局编译锁 → 快照( wiki/ + raw/ + index.db + knowledge.db 行 ) → ingest → 轮询 → QA →
     通过提交 / 不通过回滚快照；无论成败都写 job 记录（state/jobs/<id>.json + state/last_job_<slug>.json）。

回滚方式：把 tar 解回 wiki/、raw/，把 index.db 备份拷回（清 -wal/-shm），knowledge.db 行还原，
再用「page/rm 一个不存在的 ref」触发 wikiMgr.sync 重建索引（sync 会 DELETE+重写 page 表并 evict 读连接）。

用法（一般由 xcompile.spawn 拉起，别手敲）：
  python3 xworker.py <domain> --job <job_id> --trigger mcp|inbox|cron|manual [--force]
测试用环境变量：
  TX_TEST_SIMULATE_FAIL=1  快照后故意写一页垃圾页并当作 ingest 失败 → 验证回滚路径
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import topic_index
import wlib

SUDO = ["sudo", "-n"]
STRUCT_NAMES = {"index.md", "log.md", "purpose.md", "schema.md", "overview.md"}
INGEST_TIMEOUT_S = int(os.environ.get("TX_INGEST_TIMEOUT_S") or 1500)


# ── 小工具 ──────────────────────────────────────────────────────────────────


def _job_path(job_id: str) -> Path:
    return wlib.JOBS_DIR / f"{job_id}.json"


def save_job(job: dict) -> None:
    p = _job_path(job["job_id"])
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    last = wlib.STATE_DIR / f"last_job_{job['domain']}.json"
    last.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")


def _run(cmd: list[str], input_bytes: bytes | None = None, timeout: int = 180) -> subprocess.CompletedProcess:
    p = subprocess.run(cmd, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(
            f"cmd failed rc={p.returncode}: {' '.join(cmd[:4])}… stderr={p.stderr.decode(errors='ignore')[:500]}"
        )
    return p


def _sudo_py(code: str, *args: str, timeout: int = 120) -> str:
    p = _run(SUDO + ["python3", "-c", code, *args], timeout=timeout)
    return p.stdout.decode(errors="replace")


def _root(slug: str) -> Path:
    return wlib.WIKI_DATA_ROOT / wlib.wid(slug)


# ── 快照 / 回滚 ──────────────────────────────────────────────────────────────


def _tar_capture(root: Path) -> bytes:
    # 新库（draft）可能还没有 wiki/ 目录：只打包存在的目录
    names = [n for n in ("wiki", "raw") if _exists(root / n)]
    if not names:
        import io

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz"):
            pass
        return buf.getvalue()
    p = subprocess.run(SUDO + ["tar", "-C", str(root), "-czf", "-", *names], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=180)
    if p.returncode != 0:
        raise RuntimeError("tar capture failed: " + p.stderr.decode(errors="ignore")[:300])
    return p.stdout


def _exists(path: Path) -> bool:
    r = subprocess.run(SUDO + ["test", "-e", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return r.returncode == 0


def _pages_from_tar(tar_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    with tarfile.open(tar_path, "r:gz") as tf:
        for m in tf.getmembers():
            if not m.isfile() or not m.name.endswith(".md"):
                continue
            if not m.name.startswith("wiki/") or "/media/" in m.name:
                continue
            f = tf.extractfile(m)
            if f is not None:
                out[m.name] = f.read().decode("utf-8", errors="replace")
    return out


def _db_get_row(wid: str) -> dict:
    code = (
        "import sqlite3,json,sys\n"
        "con=sqlite3.connect(sys.argv[1]); con.row_factory=sqlite3.Row\n"
        "r=con.execute('select status,internal_status,sync_error,page_count,last_sync_at from knowledge_wiki where wiki_id=?',(sys.argv[2],)).fetchone()\n"
        "print(json.dumps(dict(r) if r else {}, ensure_ascii=False))\n"
    )
    return json.loads(_sudo_py(code, str(wlib.KNOWLEDGE_DB), wid) or "{}")


def _db_set_row(wid: str, row: dict) -> None:
    code = (
        "import sqlite3,sys\n"
        "con=sqlite3.connect(sys.argv[1])\n"
        "con.execute('update knowledge_wiki set status=?,internal_status=?,sync_error=?,page_count=?,last_sync_at=? where wiki_id=?',"
        "(sys.argv[2],sys.argv[3],sys.argv[4],int(sys.argv[5]),sys.argv[6],sys.argv[7]))\n"
        "con.commit(); con.close()\n"
    )
    _sudo_py(
        code,
        str(wlib.KNOWLEDGE_DB),
        str(row.get("status") or "ready"),
        str(row.get("internal_status") or "ready"),
        "" if row.get("sync_error") is None else str(row.get("sync_error")),
        str(int(row.get("page_count") or 0)),
        str(row.get("last_sync_at") or ""),
        wid,
    )


def take_snapshot(slug: str, job_dir: Path) -> dict:
    """快照：wiki/ + raw/ (tar.gz)，index.db (sqlite backup)，knowledge.db 行。"""
    root = _root(slug)
    job_dir.mkdir(parents=True, exist_ok=True)
    tar_path = job_dir / "snapshot.tar.gz"
    tar_path.write_bytes(_tar_capture(root))

    idx_path = root / "index.db"
    bak_path = job_dir / "index.db.bak"
    code = (
        "import sqlite3,sys\n"
        "src=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True)\n"
        "dst=sqlite3.connect(sys.argv[2])\n"
        "src.backup(dst); dst.close(); src.close()\n"
    )
    _sudo_py(code, str(idx_path), str(bak_path))
    # sudo 生成的文件归 root，改回当前用户
    _run(SUDO + ["chown", "-R", f"{os.getuid()}:{os.getgid()}", str(job_dir)])
    row = _db_get_row(wlib.wid(slug))
    return {"tar": str(tar_path), "index": str(bak_path), "db_row": row, "pages": _pages_from_tar(tar_path)}


def restore_snapshot(slug: str, snap: dict) -> dict:
    wid = wlib.wid(slug)
    root = _root(slug)
    tar_bytes = Path(snap["tar"]).read_bytes()
    cmd = (
        f"rm -rf -- {shlex.quote(str(root / 'wiki'))} {shlex.quote(str(root / 'raw'))} && "
        f"tar -C {shlex.quote(str(root))} -xzf -"
    )
    p = subprocess.run(SUDO + ["bash", "-c", cmd], input=tar_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=180)
    if p.returncode != 0:
        raise RuntimeError("tar restore failed: " + p.stderr.decode(errors="ignore")[:300])

    cmd2 = (
        f"rm -f {shlex.quote(str(root / 'index.db-wal'))} {shlex.quote(str(root / 'index.db-shm'))} && "
        f"cp {shlex.quote(snap['index'])} {shlex.quote(str(root / 'index.db'))}"
    )
    _run(SUDO + ["bash", "-c", cmd2], timeout=60)

    _db_set_row(wid, snap.get("db_row") or {})

    # 让 knowledge hub 重新从磁盘加载（清 wikiMgr 读连接缓存 + 启动时 register→sync 重建索引）。
    # 只重启 hub 容器（knowledge+panel），不碰 memory-core / proxy。
    restart_ok, restart_err, t_restart = True, None, 0.0
    t0r = time.time()
    try:
        _run(SUDO + ["docker", "restart", os.environ.get("TDAI_CONTAINER", "tdai-memory-hub")], timeout=180)
    except Exception as e:  # noqa: BLE001
        restart_ok, restart_err = False, f"{type(e).__name__}: {str(e)[:300]}"
    detail: dict = {}
    if restart_ok:
        deadline = time.time() + 120
        while time.time() < deadline:
            try:
                detail = wlib.k("/wiki/get", {"wiki_id": wid}, timeout=10)
                if detail.get("wiki_id"):
                    break
            except Exception:  # noqa: BLE001
                time.sleep(2)
        else:
            restart_ok, restart_err = False, "hub not ready within 120s"
    t_restart = round(time.time() - t0r, 1)

    # 验证：状态 ready、页数一致、检索可通
    pages_now = _pages_from_tar_of_dir(root)
    verify = {
        "status": detail.get("status"),
        "page_count_db": detail.get("page_count"),
        "pages_on_disk": len(pages_now),
        "pages_in_snapshot": len(snap.get("pages") or {}),
        "hub_restarted": restart_ok,
        "restart_s": t_restart,
        "restart_error": restart_err,
    }
    try:
        r = wlib.k("/wiki/search", {"wiki_id": wid, "query": "wiki", "limit": 1}, timeout=30)
        verify["search_ok"] = True
        verify["search_results"] = len(r.get("results") or [])
    except Exception as e:  # noqa: BLE001
        verify["search_ok"] = False
        verify["search_error"] = str(e)[:200]
    verify["ok"] = bool(
        verify["status"] == "ready"
        and verify["pages_on_disk"] == verify["pages_in_snapshot"]
        and verify["search_ok"]
        and restart_ok
    )
    return verify


def _pages_from_tar_of_dir(root: Path) -> dict[str, str]:
    """读当前磁盘页面（tar 到内存，再解析）。"""
    data = _tar_capture(root)
    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as f:
        f.write(data)
        tmp = Path(f.name)
    try:
        return _pages_from_tar(tmp)
    finally:
        tmp.unlink(missing_ok=True)


# ── QA ───────────────────────────────────────────────────────────────────────


def parse_fm(text: str) -> tuple[dict, str]:
    fm: dict = {}
    body = text
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            raw = text[3:end]
            body = text[end + 4:]
            key = None
            for line in raw.splitlines():
                if re.match(r"^\s*-\s+", line) and key:
                    if isinstance(fm.get(key), list):
                        fm[key].append(line.strip()[2:].strip().strip('"'))
                    continue
                m = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
                if m:
                    key, val = m.group(1), m.group(2).strip()
                    if val == "":
                        fm[key] = []
                    elif val.startswith("["):
                        try:
                            fm[key] = json.loads(val.replace("'", '"'))
                        except Exception:
                            fm[key] = [x.strip().strip('"') for x in val.strip("[]").split(",") if x.strip()]
                    else:
                        fm[key] = val.strip('"')
    return fm, body


def _norm_link(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _norm_title(s: str) -> str:
    return re.sub(r"[\s\-_/（）()【】\[\]·、,，.。:：?!？！'\"]+", "", (s or "").lower())


def _slugify(s: str) -> str:
    x = re.sub(r"[^\w\u4e00-\u9fff\- ]+", "-", (s or "").strip())
    x = re.sub(r"[\s_]+", "-", x).strip("-")
    return re.sub(r"-{2,}", "-", x).lower()


def analyze_pages(pages: dict[str, str]) -> dict:
    """对一个域的全部页面做体检（近似口径，与 wiki_audit.py 同思路）。"""
    metas = []
    for rel, text in pages.items():
        name = Path(rel).name
        if name in STRUCT_NAMES:
            continue
        fm, body = parse_fm(text)
        metas.append(
            {
                "path": rel,
                "title": str(fm.get("title") or "").strip() or Path(rel).stem,
                "has_title": bool(str(fm.get("title") or "").strip()),
                "type": str(fm.get("type") or "").strip(),
                "kind": fm.get("kind"),
                "source_type": fm.get("source_type"),
                "sources": fm.get("sources") if isinstance(fm.get("sources"), list) else [],
                "body": body,
                "len": len(body.strip()),
                "hash": hashlib.md5(re.sub(r"\s+", "", body).encode()).hexdigest() if body else "",
            }
        )

    # 链接可解析集合（近似 engine：标题 lower / 标题 slug / 路径 stem）
    resolvable = set()
    for m in metas:
        resolvable.add(_norm_link(m["title"]))
        resolvable.add(_slugify(m["title"]))
        resolvable.add(_norm_link(Path(m["path"]).stem))
        resolvable.add(_slugify(Path(m["path"]).stem))

    title_count: dict[str, list[str]] = {}
    for m in metas:
        title_count.setdefault(_norm_title(m["title"]), []).append(m["path"])
    dup_titles = {k: v for k, v in title_count.items() if k and len(v) > 1}

    total_links, unresolved = 0, 0
    unresolved_targets: dict[str, int] = {}
    for m in metas:
        for tgt in re.findall(r"\[\[(.+?)\]\]", m["body"]):
            t = _norm_link(tgt.split("|")[0])
            total_links += 1
            if t and t not in resolvable:
                unresolved += 1
                unresolved_targets[t] = unresolved_targets.get(t, 0) + 1

    missing_fields, stubs = [], []
    for m in metas:
        if not m["has_title"]:
            missing_fields.append({"path": m["path"], "field": "title"})
        if m["type"] == "entity" and not m["kind"]:
            missing_fields.append({"path": m["path"], "field": "kind"})
        if m["type"] == "source" and not m["source_type"]:
            missing_fields.append({"path": m["path"], "field": "source_type"})
        if m["type"] and m["type"] != "source" and m["len"] < 200:
            stubs.append({"path": m["path"], "chars": m["len"]})

    return {
        "pages": len(metas),
        "links_total": total_links,
        "links_unresolved": unresolved,
        "links_unresolved_rate": round(unresolved / total_links, 3) if total_links else 0.0,
        "link_unresolved_top": sorted(unresolved_targets.items(), key=lambda x: -x[1])[:10],
        "dup_titles": {k: v for k, v in list(dup_titles.items())[:20]},
        "missing_fields": missing_fields[:20],
        "stubs": stubs[:20],
        "_metas": metas,
    }


def qa_after(before_pages: dict[str, str], after_pages: dict[str, str], pending: list[str]) -> dict:
    before = {k: v for k, v in before_pages.items() if Path(k).name not in STRUCT_NAMES}
    after = {k: v for k, v in after_pages.items() if Path(k).name not in STRUCT_NAMES}
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))

    def h(x: str) -> str:
        return hashlib.md5(x.encode()).hexdigest()

    modified = sorted(k for k in (set(before) & set(after)) if h(before[k]) != h(after[k]))

    stats = analyze_pages(after_pages)
    stats_before = analyze_pages(before_pages)

    # 新 raw 有没有被任何页引用（frontmatter sources）
    pend = set(pending)
    refs = set()
    for m in stats["_metas"]:
        for s in m["sources"]:
            refs.add(os.path.basename(str(s)))
    referenced = sorted(pend & refs)

    new_pages = [p for p in stats["_metas"] if p["path"] in set(added)]
    warnings = []
    if not referenced:
        warnings.append(f"raw_not_referenced: pending={pending}")
    if added:
        if stats["missing_fields"]:
            pass
        for m in new_pages:
            if not m["has_title"] or not m["type"]:
                warnings.append(f"new_page_missing_frontmatter: {m['path']}")
            if m["type"] not in ("source",) and m["len"] < 200:
                warnings.append(f"new_page_stub(<200): {m['path']}")
    new_titles = {}
    for m in new_pages:
        new_titles.setdefault(_norm_title(m["title"]), []).append(m["path"])
    for k, v in new_titles.items():
        if k and len(v) > 1:
            warnings.append(f"new_dup_title: {v}")
    if stats["links_unresolved_rate"] - stats_before["links_unresolved_rate"] > 0.1:
        warnings.append(
            f"unresolved_link_rate_up: {stats_before['links_unresolved_rate']} -> {stats['links_unresolved_rate']}"
        )

    clean = {k: v for k, v in stats.items() if not k.startswith("_")}
    clean_before = {k: v for k, v in stats_before.items() if not k.startswith("_")}
    return {
        "added": added,
        "modified": modified,
        "removed": removed,
        "n_added": len(added),
        "n_modified": len(modified),
        "n_removed": len(removed),
        "raw_referenced": referenced,
        "raw_not_referenced": sorted(pend - refs),
        "after": clean,
        "before": clean_before,
        "warnings": warnings,
        "no_effect": (len(added) + len(modified) + len(removed) == 0 and not referenced),
    }


# ── ingest 轮询 ──────────────────────────────────────────────────────────────


def _wait_ingest(wid: str, initial_status: str | None, timeout: int) -> tuple[dict | None, bool]:
    """返回 (detail, finished)。finished=False = 超时没等到终态。"""
    t0 = time.time()
    saw_processing = initial_status == "processing"
    time.sleep(1.5)
    while time.time() - t0 < timeout:
        try:
            d = wlib.k("/wiki/get", {"wiki_id": wid}, timeout=30)
        except Exception:  # noqa: BLE001
            time.sleep(3)
            continue
        st = d.get("status")
        if st == "processing":
            saw_processing = True
        elif st in ("ready", "failed"):
            if saw_processing or time.time() - t0 > 8:
                return d, True
        time.sleep(3)
    return None, False


# ── 主流程 ───────────────────────────────────────────────────────────────────


def run(slug: str, job_id: str, trigger: str, force: bool = False) -> int:
    wlib._touch_dirs()
    job_file = _job_path(job_id)
    if job_file.is_file():
        job = json.loads(job_file.read_text(encoding="utf-8"))
    else:
        job = {"job_id": job_id, "domain": slug, "trigger": trigger, "forced": force}
    job.update(status="running", phase="starting", started_at=job.get("started_at") or wlib.now_iso(),
               updated_at=wlib.now_iso())
    save_job(job)

    lock_fh = open(wlib.LOCK_FILE, "a+")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        job.update(status="busy", phase="busy", finished_at=wlib.now_iso(),
                   error="another compile transaction holds the global lock")
        save_job(job)
        return 0

    wid = wlib.wid(slug)
    snap = None
    try:
        wlib.log(f"[{job_id}] start domain={slug} trigger={trigger} force={force}")
        detail = wlib.k("/wiki/get", {"wiki_id": wid}, timeout=30)
        if detail.get("status") == "processing":
            job.update(status="busy", phase="busy", finished_at=wlib.now_iso(), error="wiki status=processing")
            save_job(job)
            return 0

        raw = wlib.k("/wiki/raw/ls", {"wiki_id": wid}, timeout=30)
        items = raw.get("items") or []
        pending = [s.get("filename") for s in items if s.get("status") == "uploaded"]
        failed = [s.get("filename") for s in items if s.get("status") == "failed"]
        job["pending"] = pending
        job["failed_before"] = failed
        if not pending and not force and not os.environ.get("TX_TEST_SIMULATE_FAIL"):
            job.update(status="skipped", phase="done", finished_at=wlib.now_iso(), note="no pending raw sources")
            save_job(job)
            return 0

        # 1) 快照
        job_dir = wlib.SNAPS_DIR / slug / job_id
        snap = take_snapshot(slug, job_dir)
        job["snapshot"] = {"tar": snap["tar"], "index": snap["index"]}
        job["before"] = {"pages": len(snap["pages"]), "db_row": snap["db_row"]}
        job.update(phase="snapshot", updated_at=wlib.now_iso())
        save_job(job)

        # 测试钩子：模拟「编译写坏东西」再走失败→回滚
        if os.environ.get("TX_TEST_SIMULATE_FAIL"):
            wlib.k("/wiki/page/write", {"wiki_id": wid, "team_id": wlib.TEAM, "pages": [{
                "ref": "wiki/zz-tx-junk.md",
                "content": "---\ntype: concept\ntitle: ZZ TX junk\nsources: []\n---\n\njunk\n"}]}, auth=True, timeout=60)
            raise RuntimeError("TX_TEST_SIMULATE_FAIL simulated ingest failure")

        # 2) 触发 ingest + 轮询
        job.update(phase="ingest", updated_at=wlib.now_iso())
        save_job(job)
        d = wlib.k("/wiki/ingest", {"wiki_id": wid, "team_id": wlib.TEAM, "user_id": wlib.USER, "on_busy": "reject"},
                   auth=True, timeout=90)
        job["ingest_started"] = {"status": d.get("status"), "queued": d.get("queued"),
                                 "at": wlib.now_iso()}
        save_job(job)
        final, finished = _wait_ingest(wid, d.get("status"), INGEST_TIMEOUT_S)
        if not finished:
            # 还在 processing：不强行回滚（回滚可能撞上半途写入），只报超时
            job.update(status="timeout", phase="ingest", finished_at=wlib.now_iso(),
                       error=f"ingest did not finish within {INGEST_TIMEOUT_S}s (still processing?)")
            save_job(job)
            wlib.log(f"[{job_id}] TIMEOUT ingest")
            return 0

        # 3) QA
        job.update(phase="qa", updated_at=wlib.now_iso())
        after_pages = _pages_from_tar_of_dir(_root(slug))
        qa = qa_after(snap["pages"], after_pages, pending)
        job["qa"] = {k: v for k, v in qa.items() if k != "warnings"}
        job["qa_warnings"] = qa["warnings"]
        job["after"] = {"status": (final or {}).get("status"), "page_count": (final or {}).get("page_count"),
                        "sync_error": (final or {}).get("sync_error")}
        save_job(job)

        ingest_failed = (final or {}).get("status") != "ready"
        need_rollback = bool(ingest_failed or qa["no_effect"])
        if need_rollback:
            reason = "ingest_failed" if ingest_failed else "no_effect"
            job.update(phase="rollback", rollback_reason=reason)
            save_job(job)
            verify = restore_snapshot(slug, snap)
            job["rollback"] = verify
            job.update(
                status="rolled_back" if verify.get("ok") else "rollback_failed",
                phase="done",
                finished_at=wlib.now_iso(),
                error=((final or {}).get("sync_error") or reason),
            )
            save_job(job)
            wlib.log(f"[{job_id}] ROLLED BACK reason={reason} verify_ok={verify.get('ok')}")
            return 0

        # 4) 成功提交
        job.update(status="ok", phase="done", finished_at=wlib.now_iso())
        save_job(job)
        try:
            topic_index.refresh_domain(slug)
        except Exception as e:  # noqa: BLE001
            wlib.log(f"[{job_id}] topic_index/semantic_index refresh failed: {e}")
        if wlib.env_bool("TDAI_AUTO_RENDER_VIEWS", default=False) and slug != "personal":
            try:
                # 部署布局里 pipeline 与 mcp 不同级：pipeline/ 在仓库内，tdai-wiki-pipeline/ 在部署目录
                cands = [
                    Path(os.environ["TDAI_PIPE_DIR"]) if os.environ.get("TDAI_PIPE_DIR") else None,
                    Path(__file__).resolve().parent.parent / "pipeline",
                    Path(__file__).resolve().parent.parent / "tdai-wiki-pipeline",
                ]
                pipe_dir = next((p for p in cands if p and p.is_dir()), None)
                if pipe_dir and str(pipe_dir) not in sys.path:
                    sys.path.insert(0, str(pipe_dir))
                import wiki_views  # noqa: E402

                wiki_views.refresh_domain_index(slug, apply=True)
            except Exception as e:  # noqa: BLE001
                wlib.log(f"[{job_id}] wiki_views auto-render failed: {e}")
        wlib.log(f"[{job_id}] OK added={qa['n_added']} modified={qa['n_modified']} removed={qa['n_removed']} "
                 f"warnings={len(qa['warnings'])}")
        return 0
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
        wlib.log(f"[{job_id}] ERROR {err}")
        # 有快照且还没进入 ingest 成功态 → 尝试回滚；否则只记失败
        if snap is not None:
            try:
                verify = restore_snapshot(slug, snap)
                job["rollback"] = verify
                job.update(status="rolled_back" if verify.get("ok") else "rollback_failed", phase="done",
                           finished_at=wlib.now_iso(), error=err)
            except Exception as e2:  # noqa: BLE001
                job.update(status="failed", phase="done", finished_at=wlib.now_iso(),
                           error=err + f" | rollback_error={type(e2).__name__}: {e2}")
        else:
            job.update(status="failed", phase="done", finished_at=wlib.now_iso(), error=err)
        save_job(job)
        return 1
    finally:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
        except Exception:  # noqa: BLE001
            pass
        lock_fh.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("domain")
    ap.add_argument("--job", required=True)
    ap.add_argument("--trigger", default="manual")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    return run(a.domain, a.job, a.trigger, a.force)


if __name__ == "__main__":
    raise SystemExit(main())
