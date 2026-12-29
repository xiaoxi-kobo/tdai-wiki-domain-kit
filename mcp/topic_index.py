#!/usr/bin/env python3
"""topic_index.py — 全库页面主题目录（向后兼容接口，底层委托 semantic_index.py）。

用途：
  - 给 router / gateway 做「路由前查同题与别名」的确定性信号；
  - 同步维护 SQLite 语义侧车（state/semantic_index.db）与 JSON 快照（state/topic_index.json）。

用法：
  python3 topic_index.py rebuild [--no-embed]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import semantic_index
import wlib

STRUCT_NAMES = wlib.STRUCT_NAMES


def rebuild(use_embeddings: bool = True, read_frontmatter: bool = True) -> dict:
    semantic_index.rebuild(use_embeddings=use_embeddings, read_frontmatter=read_frontmatter)
    return load()


def refresh_domain(slug: str, use_embeddings: bool = True, read_frontmatter: bool = True) -> int:
    stats = semantic_index.refresh_domain(slug, use_embeddings=use_embeddings, read_frontmatter=read_frontmatter)
    return int(stats.get("domain_pages") or 0)


def load() -> dict:
    try:
        return json.loads(wlib.TOPIC_INDEX.read_text(encoding="utf-8"))
    except Exception:
        pages = semantic_index.load_pages()
        return {"built_at": wlib.now_iso() if pages else None, "pages": pages}


def main() -> int:
    ap = argparse.ArgumentParser(description="Rebuild or inspect topic_index")
    ap.add_argument("action", nargs="?", default="rebuild", choices=["rebuild"])
    ap.add_argument("--no-embed", action="store_true")
    a = ap.parse_args()
    data = rebuild(use_embeddings=not a.no_embed)
    print(json.dumps({"pages": len(data.get("pages") or []), "built_at": data.get("built_at")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
