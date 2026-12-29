#!/usr/bin/env python3
"""wiki_views.py — 按页面 frontmatter 的逻辑专题（topic）自动渲染二级分组 wiki/index.md。

设计目的：
  把「人类目录美观」从「物理拆域」里彻底剥离。一个大域可以包含 50~150 页，通过 frontmatter 的
  `topic`（或 `category`）字段自动分组渲染 `wiki/index.md`，拆分/合并分组只改标签、零迁库零断链。

用法：
  ./wiki_views.py --domain <slug> --dry-run
  ./wiki_views.py --domain <slug> --apply
  ./wiki_views.py --all --apply
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

PIPE_DIR = Path(__file__).resolve().parent
MCP_DIR = Path(os.environ.get("TDAI_MCP_DIR") or (PIPE_DIR.parent / "mcp"))
for p in (str(PIPE_DIR), str(MCP_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import kb  # noqa: E402
import wlib  # noqa: E402

GROUP_ORDER = [
    ("source", "Sources"),
    ("entity", "Entities"),
    ("concept", "Concepts"),
    ("comparison", "Comparisons"),
    ("synthesis", "Synthesis"),
]
STRUCTURAL = wlib.STRUCT_NAMES


def _rel_wiki_path(path: str) -> str:
    return path[5:] if path.startswith("wiki/") else path


def render_grouped_index(
    pages: list[dict[str, Any]],
    *,
    domain_name: str = "",
    topic_labels: dict[str, str] | None = None,
) -> str:
    """将页面列表渲染为按 topic 分组（无 topic 则按 type 分组）的 Markdown index.md。"""
    topic_labels = topic_labels or {}
    content_pages = []
    for p in pages:
        rel = _rel_wiki_path(str(p.get("path") or ""))
        if not rel or rel in STRUCTURAL:
            continue
        content_pages.append(
            {
                "rel": rel,
                "title": str(p.get("title") or Path(rel).stem).strip(),
                "type": str(p.get("type") or "").strip(),
                "topic": str(p.get("topic") or "").strip(),
                "description": str(p.get("description") or "").strip(),
            }
        )

    has_topics = any(p["topic"] for p in content_pages)
    heading = f"# {domain_name} · Index" if domain_name else "# Index"
    out = [heading, ""]

    if has_topics:
        by_topic: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in content_pages:
            key = p["topic"] or "_general"
            by_topic[key].append(p)
        ordered_keys = sorted(k for k in by_topic if k != "_general")
        if "_general" in by_topic:
            ordered_keys.append("_general")
        for key in ordered_keys:
            label = topic_labels.get(key) or ("General" if key == "_general" else key)
            out.append(f"## {label}")
            out.append("")
            for item in sorted(by_topic[key], key=lambda x: (x["type"], x["title"])):
                suffix = f" - {item['description']}" if item["description"] else ""
                tag = f" `{item['type']}`" if item["type"] else ""
                out.append(f"* [{item['title']}](/wiki/{item['rel']}){tag}{suffix}")
            out.append("")
        return "\n".join(out).rstrip() + "\n"

    # 无 topic 标签时兼容原生按 type 分组格式
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in content_pages:
        by_type[p["type"]].append(p)
    done: set[str] = set()
    for typ, title_label in GROUP_ORDER:
        items = by_type.get(typ)
        if not items:
            continue
        done.add(typ)
        out += [f"## {title_label}", ""]
        for item in sorted(items, key=lambda x: x["title"]):
            suffix = f" - {item['description']}" if item["description"] else ""
            out.append(f"* [{item['title']}](/wiki/{item['rel']}){suffix}")
        out.append("")
    for typ in sorted(t for t in by_type if t not in done):
        items = by_type[typ]
        out += [f"## {(typ or 'Other').capitalize()}", ""]
        for item in sorted(items, key=lambda x: x["title"]):
            suffix = f" - {item['description']}" if item["description"] else ""
            out.append(f"* [{item['title']}](/wiki/{item['rel']}){suffix}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def fetch_enriched_pages(wid: str) -> list[dict[str, Any]]:
    items = kb.call("/wiki/page/ls", {"wiki_id": wid}, auth=False).get("items") or []
    pages: list[dict[str, Any]] = []
    by_path: dict[str, dict[str, Any]] = {}
    for p in items:
        path = str(p.get("path") or "")
        if Path(path).name in STRUCTURAL:
            continue
        rec = {
            "path": path,
            "title": str(p.get("title") or Path(path).stem).strip(),
            "type": str(p.get("type") or "").strip(),
            "description": str(p.get("description") or "").strip(),
            "topic": "",
        }
        pages.append(rec)
        by_path[path] = rec

    refs = list(by_path.keys())
    for i in range(0, len(refs), 20):
        chunk = refs[i: i + 20]
        rd = kb.call("/wiki/page/read", {"wiki_id": wid, "refs": chunk}, auth=False)
        for it in rd.get("items") or []:
            if it.get("not_found"):
                continue
            ref = it.get("ref") or it.get("path") or ""
            if ref not in by_path:
                continue
            fm, _ = wlib.parse_frontmatter(it.get("content") or "")
            topic = str(fm.get("topic") or fm.get("category") or "").strip()
            if topic:
                by_path[ref]["topic"] = topic
            if fm.get("title") and not by_path[ref]["title"]:
                by_path[ref]["title"] = str(fm["title"]).strip()
            if fm.get("description") and not by_path[ref]["description"]:
                by_path[ref]["description"] = str(fm["description"]).strip()
    return pages


def write_index_file(wid: str, content: str) -> None:
    """将渲染好的 index.md 写回目标 wiki（支持本地卷直写或 docker exec 写容器）。"""
    local_root = os.environ.get("TDAI_WIKI_DATA_ROOT")
    if local_root:
        try:
            target = Path(local_root) / wid / "wiki" / "index.md"
            if target.parent.is_dir() and os.access(target.parent, os.W_OK):
                target.write_text(content, encoding="utf-8")
                return
        except PermissionError:
            pass
    container = os.environ.get("TDAI_CONTAINER", "tdai-memory-hub")
    team = os.environ.get("ROUTER_TEAM") or os.environ.get("TDAI_TEAM_ID") or ""
    if not team:
        raise RuntimeError("missing TDAI_TEAM_ID for container index.md write")
    remote_path = f"/data/knowledge/default/{team}/{wid}/wiki/index.md"
    subprocess.run(
        ["sudo", "-n", "docker", "exec", "-i", container, "sh", "-c", f"cat > {remote_path}"],
        input=content.encode("utf-8"),
        check=True,
    )


def refresh_domain_index(slug: str, *, apply: bool = False) -> dict[str, Any]:
    doms = wlib.domains()
    if slug not in doms:
        raise ValueError(f"unknown domain '{slug}'")
    cfg = doms[slug]
    wid = cfg["wiki_id"]
    pages = fetch_enriched_pages(wid)
    rendered = render_grouped_index(
        pages,
        domain_name=cfg.get("name") or slug,
        topic_labels=cfg.get("topic_labels") if isinstance(cfg.get("topic_labels"), dict) else None,
    )
    if apply:
        write_index_file(wid, rendered)
    return {
        "domain": slug,
        "wiki_id": wid,
        "pages": len(pages),
        "topics": sorted({p["topic"] for p in pages if p["topic"]}),
        "applied": apply,
        "preview": rendered[:1200],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Render topic-grouped wiki/index.md")
    ap.add_argument("--domain", default="", help="单个域 slug")
    ap.add_argument("--all", action="store_true", help="刷新全部域")
    ap.add_argument("--apply", action="store_true", help="真正写入 wiki/index.md（默认 dry-run）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if not a.domain and not a.all:
        raise SystemExit("请指定 --domain <slug> 或 --all")
    targets = list(wlib.domains().keys()) if a.all else [a.domain]
    results = []
    for slug in targets:
        results.append(refresh_domain_index(slug, apply=bool(a.apply and not a.dry_run)))
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
