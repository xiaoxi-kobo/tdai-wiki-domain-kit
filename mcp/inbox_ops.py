#!/usr/bin/env python3
"""inbox_ops.py — 本地 inbox 暂存池的查看、重跑路由、手动指派与归档清理。

填补 DESIGN-NOTES 中的已知缺口：判不准进 inbox 的文档现在可以批量重试、人工指派或归档，不丢失审计记录。

用法：
  python3 inbox_ops.py list [--limit 20]
  python3 inbox_ops.py retry <inbox_id> [--no-llm]
  python3 inbox_ops.py retry-all [--no-llm]
  python3 inbox_ops.py assign <inbox_id> <domain>
  python3 inbox_ops.py discard <inbox_id> [--reason "..."]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gateway
import wlib


def _inbox_file(inbox_id: str) -> Path:
    safe = Path(inbox_id).name
    if safe != inbox_id or ".." in inbox_id or "/" in inbox_id or "\\" in inbox_id:
        raise ValueError(f"invalid inbox_id: {inbox_id}")
    return wlib.INBOX_DIR / f"{safe}.json"


def _archive(path: Path, subdir: str, extra: dict[str, Any]) -> str:
    dst_dir = wlib.INBOX_DIR / subdir
    dst_dir.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = {"raw": path.read_text(encoding="utf-8", errors="replace")}
    data["archived_at"] = wlib.now_iso()
    data.update(extra)
    dst = dst_dir / path.name
    dst.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    path.unlink(missing_ok=True)
    return str(dst)


def list_inbox(limit: int = 20) -> list[dict[str, Any]]:
    d = wlib.INBOX_DIR
    files = sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True) if d.is_dir() else []
    out: list[dict[str, Any]] = []
    for p in files[: max(1, min(int(limit), 100))]:
        try:
            j = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        out.append(
            {
                "inbox_id": j.get("inbox_id") or p.stem,
                "title": j.get("title"),
                "summary": j.get("summary"),
                "author": j.get("author"),
                "source_kind": j.get("source_kind") or "mcp",
                "created_at": j.get("created_at"),
                "why": (j.get("route") or {}).get("why"),
                "candidates": ((j.get("route") or {}).get("candidates") or [])[:3],
            }
        )
    return out


def resolve_inbox(
    inbox_id: str,
    action: str = "retry",
    *,
    domain: str | None = None,
    reason: str = "",
    use_llm: bool = True,
    use_embeddings: bool = True,
    use_ks_search: bool = True,
) -> dict[str, Any]:
    """处理单条 inbox 文档：retry（重跑自动路由）/ assign（人工指定域）/ discard（归档丢弃）。"""
    action = (action or "").strip().lower()
    if action not in ("retry", "assign", "discard"):
        raise ValueError(f"unknown action '{action}'; valid: retry, assign, discard")
    p = _inbox_file(inbox_id)
    if not p.is_file():
        return {"ok": False, "reason": "not_found", "inbox_id": inbox_id}

    item = json.loads(p.read_text(encoding="utf-8"))
    if action == "discard":
        archived = _archive(p, "discarded", {"resolution": "discarded", "reason": reason})
        wlib.audit({"op": "inbox_discard", "inbox_id": inbox_id, "reason": reason, "archived": archived})
        return {"ok": True, "action": "discard", "inbox_id": inbox_id, "archived": archived}

    if action == "assign":
        if not domain:
            raise ValueError("domain is required when action='assign'")
        res = gateway.write_document(
            title=item.get("title") or inbox_id,
            content=item.get("content") or "",
            author=item.get("author") or "inbox-assign",
            summary=item.get("summary") or "",
            domain=domain,
            source_kind=item.get("source_kind") or "mcp",
            topic=item.get("topic") or "",
            use_llm=False,
            use_embeddings=use_embeddings,
            use_ks_search=False,
        )
        archived = _archive(p, "processed", {"resolution": "assigned", "domain": domain, "result": res})
        wlib.audit({"op": "inbox_assign", "inbox_id": inbox_id, "domain": domain, "filename": res.get("filename")})
        return {"ok": True, "action": "assign", "inbox_id": inbox_id, "archived": archived, "write": res}

    # retry：重跑统一路由器，若仍 unsure 则保留原条目不重复建新 inbox 文件
    import router as _router

    tr: dict[str, Any] = {}
    r = _router.route(
        item.get("title") or inbox_id,
        item.get("content") or "",
        item.get("summary") or "",
        use_llm=use_llm,
        use_embeddings=use_embeddings,
        use_ks_search=use_ks_search,
        trace=tr,
    )
    if not r.get("domain"):
        item["last_retry_at"] = wlib.now_iso()
        item["route"] = {
            k: r.get(k)
            for k in ("why", "confidence", "exact_title_domains", "alias_match_domains", "hits", "candidates")
        }
        item["trace"] = tr
        p.write_text(json.dumps(item, ensure_ascii=False, indent=1), encoding="utf-8")
        return {
            "ok": False,
            "action": "retry",
            "inbox_id": inbox_id,
            "reason": "still_unsure",
            "why": r.get("why"),
            "confidence": r.get("confidence"),
        }

    chosen = r["domain"]
    res = gateway.write_document(
        title=item.get("title") or inbox_id,
        content=item.get("content") or "",
        author=item.get("author") or "inbox-retry",
        summary=item.get("summary") or "",
        domain=chosen,
        source_kind=item.get("source_kind") or "mcp",
        topic=item.get("topic") or "",
        use_llm=False,
        use_embeddings=use_embeddings,
        use_ks_search=False,
    )
    archived = _archive(p, "processed", {"resolution": "retried", "domain": chosen, "route": r, "result": res})
    wlib.audit({"op": "inbox_retry_ok", "inbox_id": inbox_id, "domain": chosen, "filename": res.get("filename")})
    return {"ok": True, "action": "retry", "inbox_id": inbox_id, "domain": chosen, "archived": archived, "write": res}


def retry_all(
    *,
    use_llm: bool = True,
    use_embeddings: bool = True,
    use_ks_search: bool = True,
) -> dict[str, Any]:
    items = list_inbox(limit=100)
    resolved: list[dict[str, Any]] = []
    still_pending: list[dict[str, Any]] = []
    for it in items:
        r = resolve_inbox(
            it["inbox_id"],
            "retry",
            use_llm=use_llm,
            use_embeddings=use_embeddings,
            use_ks_search=use_ks_search,
        )
        if r.get("ok"):
            resolved.append(r)
        else:
            still_pending.append(r)
    return {"total": len(items), "resolved": len(resolved), "still_pending": len(still_pending), "details": resolved + still_pending}


def main() -> int:
    ap = argparse.ArgumentParser(description="Manage local wiki inbox items")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ls = sub.add_parser("list")
    p_ls.add_argument("--limit", type=int, default=20)

    p_r = sub.add_parser("retry")
    p_r.add_argument("inbox_id")
    p_r.add_argument("--no-llm", action="store_true")
    p_r.add_argument("--no-embed", action="store_true")

    p_ra = sub.add_parser("retry-all")
    p_ra.add_argument("--no-llm", action="store_true")
    p_ra.add_argument("--no-embed", action="store_true")

    p_as = sub.add_parser("assign")
    p_as.add_argument("inbox_id")
    p_as.add_argument("domain")

    p_ds = sub.add_parser("discard")
    p_ds.add_argument("inbox_id")
    p_ds.add_argument("--reason", default="")

    a = ap.parse_args()
    if a.cmd == "list":
        res = list_inbox(limit=a.limit)
    elif a.cmd == "retry":
        res = resolve_inbox(a.inbox_id, "retry", use_llm=not a.no_llm, use_embeddings=not a.no_embed)
    elif a.cmd == "retry-all":
        res = retry_all(use_llm=not a.no_llm, use_embeddings=not a.no_embed)
    elif a.cmd == "assign":
        res = resolve_inbox(a.inbox_id, "assign", domain=a.domain)
    else:
        res = resolve_inbox(a.inbox_id, "discard", reason=a.reason)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
