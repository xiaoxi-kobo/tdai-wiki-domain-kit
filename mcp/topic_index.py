#!/usr/bin/env python3
"""topic_index.py — 跨 19 域的主题目录（页标题/路径/类型/摘要），写进 state/topic_index.json。

用途：给 router 做「路由前查同题」的确定性信号，后续跨域 GC / 新域切分也读它。
数据来自 /wiki/page/ls（服务端真源）；每次编译事务结束后刷新该域条目。

用法：python3 topic_index.py rebuild   # 全量重建
"""
from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wlib

STRUCT_NAMES = {"index.md", "log.md", "purpose.md", "schema.md", "overview.md"}


def _fetch(slug: str, cfg: dict) -> list[dict]:
    d = wlib.k("/wiki/page/ls", {"wiki_id": cfg["wiki_id"]}, timeout=30)
    items = d.get("items") or d.get("pages") or []
    out = []
    for p in items:
        path = str(p.get("path") or "")
        if Path(path).name in STRUCT_NAMES:
            continue
        if p.get("type") in ("structural", "purpose", "schema"):
            continue
        out.append(
            {
                "domain": slug,
                "title": p.get("title") or Path(path).stem,
                "path": path,
                "type": p.get("type"),
                "description": (p.get("description") or "")[:200],
            }
        )
    return out


def rebuild() -> dict:
    wlib._touch_dirs()
    m = wlib.domains()
    with ThreadPoolExecutor(max_workers=8) as ex:
        chunks = list(ex.map(lambda kv: _fetch(*kv), m.items()))
    pages = [p for chunk in chunks for p in chunk]
    data = {"built_at": wlib.now_iso(), "pages": pages}
    tmp = wlib.TOPIC_INDEX.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
    tmp.replace(wlib.TOPIC_INDEX)
    wlib.log(f"topic_index rebuild: {len(pages)} pages / {len(m)} domains")
    return data


def refresh_domain(slug: str) -> int:
    m = wlib.domains()
    if slug not in m:
        return 0
    entries = _fetch(slug, m[slug])
    data = load()
    pages = [p for p in data.get("pages", []) if p.get("domain") != slug] + entries
    data = {"built_at": wlib.now_iso(), "pages": pages}
    tmp = wlib.TOPIC_INDEX.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
    tmp.replace(wlib.TOPIC_INDEX)
    return len(entries)


def load() -> dict:
    try:
        return json.loads(wlib.TOPIC_INDEX.read_text(encoding="utf-8"))
    except Exception:
        return {"built_at": None, "pages": []}


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "rebuild":
        data = rebuild()
        print(json.dumps({"pages": len(data["pages"]), "built_at": data["built_at"]}, ensure_ascii=False))
    else:
        print("usage: topic_index.py rebuild")
