#!/usr/bin/env python3
"""gateway.py — 统一写入网关（MCP wiki_write 与 L1 pipeline 共用同一套写入、查重与 Merge Hint 规范）。

解决的核心问题：
  1. 消除 MCP 写入与 TDAI L1 批处理写入的两套不一致逻辑；
  2. 写入 raw 前自动做全库候选召回，向 raw 源头注入「显式合并提示（Merge Hint）」，
     让底层混元 4-Flash 等小模型在 /wiki/ingest 时优先合并更新已有页面，而非反复创建近似标题新页；
  3. 识别跨域近似页并输出 `cross_domain_warnings` 告警，防止静默跨域重复；
  4. 支持 `idempotency_key` 幂等保护、覆盖前自动备份、低置信统一落本地 inbox。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import router as _router
import semantic_index
import wlib

MAX_CONTENT_CHARS = 200_000
MERGE_HINT_MIN_SCORE = 0.68
CROSS_DOMAIN_WARN_SCORE = 0.78
MAX_IDEMPOTENCY_KEYS = 5000

_IDEMP_LOCK = threading.Lock()


def _idempotency_file() -> Path:
    return wlib.STATE_DIR / "idempotency.json"


def _load_idempotency() -> dict[str, dict[str, Any]]:
    try:
        return json.loads(_idempotency_file().read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_idempotency(data: dict[str, dict[str, Any]]) -> None:
    if len(data) > MAX_IDEMPOTENCY_KEYS:
        ordered = sorted(data.items(), key=lambda kv: kv[1].get("ts") or "")
        data = dict(ordered[-MAX_IDEMPOTENCY_KEYS:])
    wlib.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _idempotency_file().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_idempotency_file())


def build_merge_hints(
    target_domain: str,
    candidates: list[dict[str, Any]],
    *,
    topic: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """根据全库候选生成 (in_domain_hints, cross_domain_warnings, hint_markdown)。"""
    in_dom: list[dict[str, Any]] = []
    cross_dom: list[dict[str, Any]] = []
    for c in candidates or []:
        score = float(c.get("score") or 0.0)
        kind = str(c.get("match_kind") or "")
        is_strong = kind in ("exact_title", "alias_match")
        if c.get("domain") == target_domain:
            if is_strong or score >= MERGE_HINT_MIN_SCORE:
                in_dom.append(
                    {
                        "title": c.get("title"),
                        "path": c.get("path"),
                        "score": round(score, 3),
                        "match_kind": kind,
                    }
                )
        else:
            if is_strong or score >= CROSS_DOMAIN_WARN_SCORE:
                cross_dom.append(
                    {
                        "domain": c.get("domain"),
                        "title": c.get("title"),
                        "path": c.get("path"),
                        "score": round(score, 3),
                        "match_kind": kind,
                    }
                )

    in_dom = in_dom[:3]
    cross_dom = cross_dom[:3]
    lines: list[str] = []
    if in_dom:
        lines.append("> [编译合并提示] 目标域内已存在高度相关页面，请优先**合并更新**对应已有页，禁止新建近似标题重复页：")
        for h in in_dom:
            lines.append(
                f"> - 已有页：《{h['title']}》（路径：`{h['path']}`，匹配：{h['match_kind']} / {h['score']}）"
            )
        lines.append("> 若本次事实与旧内容冲突，请以最新事实为准更新正文，并将旧值保留在变更说明中。")
    if topic:
        lines.append(f"> [逻辑专题提示] 建议在目标页 frontmatter 保留 `topic: {topic}` 以便目录视图归类。")
    return in_dom, cross_dom, "\n".join(lines)


def _save_to_inbox(
    title: str,
    summary: str,
    author: str,
    content: str,
    route_result: dict[str, Any],
    trace: dict[str, Any],
    *,
    source_kind: str = "mcp",
    topic: str = "",
) -> dict[str, Any]:
    wlib.INBOX_DIR.mkdir(parents=True, exist_ok=True)
    slug_part = wlib.slugify(title, max_len=40) or "doc"
    inbox_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{slug_part}"
    # 同秒碰撞保护
    target = wlib.INBOX_DIR / f"{inbox_id}.json"
    seq = 1
    while target.exists():
        inbox_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{seq}-{slug_part}"
        target = wlib.INBOX_DIR / f"{inbox_id}.json"
        seq += 1

    item = {
        "inbox_id": inbox_id,
        "title": title,
        "summary": summary,
        "author": author,
        "source_kind": source_kind,
        "topic": topic,
        "content": content,
        "created_at": wlib.now_iso(),
        "route": {
            k: route_result.get(k)
            for k in ("why", "confidence", "exact_title_domains", "alias_match_domains", "hits", "candidates")
        },
        "trace": trace,
    }
    target.write_text(json.dumps(item, ensure_ascii=False, indent=1), encoding="utf-8")
    wlib.audit(
        {
            "op": "write_pending",
            "source_kind": source_kind,
            "inbox_id": inbox_id,
            "title": title,
            "author": author,
            "why": route_result.get("why"),
            "confidence": route_result.get("confidence"),
        }
    )
    return {
        "written": False,
        "pending": True,
        "inbox_id": inbox_id,
        "reason": "unsure",
        "why": route_result.get("why"),
        "confidence": route_result.get("confidence"),
        "candidates": (route_result.get("candidates") or [])[:5],
        "note": "路由不确定，未写入任何域；已放入本地 inbox（可用 wiki_inbox / wiki_inbox_resolve 查看或重试）。",
    }


def write_document(
    *,
    title: str,
    content: str,
    author: str,
    summary: str = "",
    domain: str | None = None,
    filename: str = "",
    source_kind: str = "mcp",
    topic: str = "",
    idempotency_key: str = "",
    use_llm: bool = True,
    use_embeddings: bool = True,
    use_ks_search: bool = True,
) -> dict[str, Any]:
    """统一写入口：幂等检查 → 判域与候选召回 → 注入 Merge Hint → 覆盖备份 → /wiki/raw/write → 审计。"""
    title = (title or "").strip()
    if not title:
        raise ValueError("title is required")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("content is required")
    if len(content) > MAX_CONTENT_CHARS:
        raise ValueError(f"content too large: {len(content)} chars > {MAX_CONTENT_CHARS}")
    author = (author or "").strip()
    if not author:
        raise ValueError("author is required")
    summary = (summary or "").strip()[:600]
    topic = (topic or "").strip()[:60]
    idempotency_key = (idempotency_key or "").strip()[:120]

    if idempotency_key:
        with _IDEMP_LOCK:
            seen = _load_idempotency()
            if idempotency_key in seen:
                prev = dict(seen[idempotency_key])
                prev["deduplicated"] = True
                prev["note"] = "命中 idempotency_key，跳过重复写入"
                return prev

    domains = wlib.domains()
    route_info: dict[str, Any]
    candidates: list[dict[str, Any]] = []

    if domain:
        if domain not in domains:
            raise ValueError(f"unknown domain {domain}; valid: {', '.join(domains.keys())}")
        route_info = {"how": "caller_hint", "confidence": 1.0, "why": "调用方指定"}
        # 即便调用方显式指定域，也做一次侧车候选召回以注入 Merge Hint 与跨域告警
        candidates = semantic_index.find_candidates(
            title, summary, content, top_k=6, use_embeddings=use_embeddings
        )
    else:
        tr: dict[str, Any] = {}
        r = _router.route(
            title,
            content,
            summary,
            use_llm=use_llm,
            use_embeddings=use_embeddings,
            use_ks_search=use_ks_search,
            trace=tr,
        )
        if not r.get("domain"):
            return _save_to_inbox(
                title, summary, author, content, r, tr, source_kind=source_kind, topic=topic
            )
        domain = r["domain"]
        candidates = r.get("candidates") or []
        route_info = {
            "how": r.get("how"),
            "confidence": r.get("confidence"),
            "why": r.get("why"),
            "exact": r.get("exact_title_domains"),
            "alias": r.get("alias_match_domains"),
            "hits": [h.get("title") for h in (r.get("hits") or [])[:3]],
        }

    wid = domains[domain]["wiki_id"]
    fn = (filename or "").strip() or (wlib.slugify(title) + ".md")
    fn = fn.replace("\\", "_").replace("/", "_")
    if not fn.lower().endswith((".md", ".markdown", ".txt")):
        fn += ".md"
    if ".." in fn or fn.startswith("."):
        raise ValueError("invalid filename")

    raw = wlib.k("/wiki/raw/ls", {"wiki_id": wid}, timeout=30)
    existing = {s.get("filename"): s for s in (raw.get("items") or [])}
    overwritten = fn in existing
    prev_backup = None
    if overwritten:
        try:
            old = wlib.k("/wiki/raw/read", {"wiki_id": wid, "filenames": [fn]}, timeout=30)
            old_content = (old.get("items") or [{}])[0].get("content") or ""
            prev_backup = wlib.backup_text("raw-overwrite", f"{domain}-{fn}", old_content)
        except Exception:
            prev_backup = None

    merge_hints, cross_warnings, hint_md = build_merge_hints(domain, candidates, topic=topic)
    stamp = wlib.now_iso()
    header_lines = [f"> 来源：{author} · 写入时间：{stamp} · 通道：{source_kind}"]
    if hint_md:
        header_lines.append(hint_md)
    final = "\n".join(header_lines) + "\n\n" + content.rstrip() + "\n"

    try:
        wlib.k(
            "/wiki/raw/write",
            {
                "team_id": wlib.TEAM,
                "user_id": wlib.USER,
                "wiki_id": wid,
                "files": [{"filename": fn, "content": final, "encoding": "utf8"}],
            },
            auth=True,
            timeout=60,
        )
    except wlib.KErr as e:
        raise RuntimeError(f"写入失败: {e.message} (code={e.code} http={e.http})")

    detail = wlib.k("/wiki/get", {"wiki_id": wid}, timeout=30)
    wlib.audit(
        {
            "op": "write",
            "source_kind": source_kind,
            "domain": domain,
            "wiki_id": wid,
            "filename": fn,
            "author": author,
            "title": title,
            "topic": topic,
            "chars": len(content),
            "overwritten": overwritten,
            "wiki_status": detail.get("status"),
            "route": route_info,
            "merge_hints": merge_hints,
            "cross_domain_warnings": cross_warnings,
            "idempotency_key": idempotency_key or None,
            "summary": summary[:200],
        }
    )

    resp: dict[str, Any] = {
        "ok": True,
        "written": True,
        "domain": domain,
        "filename": fn,
        "chars": len(content),
        "overwritten": overwritten,
        "routed_by": route_info.get("how"),
        "route_confidence": route_info.get("confidence"),
        "wiki_status_now": detail.get("status"),
        "merge_hints": merge_hints,
        "cross_domain_warnings": cross_warnings,
        "next": "调用 wiki_compile(domain) 触发编译，然后 wiki_status(domain) 轮询到 status=ready，再 wiki_search 验证",
    }
    if route_info.get("why"):
        resp["route_why"] = route_info["why"]
    if prev_backup:
        resp["prev_backup"] = prev_backup
    if detail.get("status") == "processing":
        resp["note"] = "该域正在编译中；等 wiki_status=ready 后再调一次 wiki_compile(domain)，否则新源要等下一轮编译"
    elif cross_warnings:
        resp["note"] = "检测到其他域存在高度相似页面（见 cross_domain_warnings），请留意是否需要后续归并"

    if idempotency_key:
        with _IDEMP_LOCK:
            seen = _load_idempotency()
            seen[idempotency_key] = {
                "ok": True,
                "written": True,
                "domain": domain,
                "filename": fn,
                "ts": stamp,
            }
            _save_idempotency(seen)

    return resp
