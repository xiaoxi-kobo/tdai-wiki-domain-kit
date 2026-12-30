#!/usr/bin/env python3
"""router.py — 统一判域与防重候选路由器（MCP wiki_write 与 L1 pipeline 共用）。

流程（单一防线，L1 批处理与在线 MCP 共享同一套逻辑与阈值）：
  1) 全库语义侧车召回（semantic_index）：精确标题 / aliases 硬命中 + 向量/词法混合 Top-K。
     若精确标题或别名命中唯一域 → 直接落该域（confidence=1.0，不消耗 LLM）。
  2) 跨全部域 KS BM25 检索：把已有相关页当「同主题证据」喂给分类器。
  3) LLM 分类（ROUTER_MODEL，默认 glm-5.3-flash）：只准选一个现有域或 unsure，带 confidence。
  4) 多域同题历史重复时，用侧车 + BM25 证据择一；LLM 挂了用别名关键词兜底（命中 >=2 才敢落域）。
  5) 低置信 / unsure → 返回 domain=None（调用方落本地 inbox，不硬塞错域）。

同时返回 `candidates`（供 gateway 注入 Merge Hint 防重，并检测跨域重复告警）。
只判域、不写盘。
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import semantic_index
import topic_index
import wlib

CONF_MIN = 0.45
STRUCT_NAMES = wlib.STRUCT_NAMES

SYSTEM = """你是团队知识库的「域路由器」。给你全部域的清单、全库已有相关页（含精确/语义/BM25 命中）、
一篇待写入文档的标题/摘要/正文开头，判断这篇文档应该进入哪个域。

规则：
1. 只能选清单里的一个域，或 "unsure"。
2. 若命中里有同题/同主题的已有页面，优先选它所在的域（同主题必须同域，避免跨域重复）。
3. 一篇文档只进一个域；横跨两域时，选读者最可能先去找的那个域。
4. 确实不属于任何现有域 → "unsure"，不要硬塞。

只输出 JSON：{"domain":"<slug|unsure>","confidence":0.0~1.0,"why":"10字内"}"""


def _exact_title_or_alias_hits(title: str, pages: list[dict]) -> tuple[list[dict], list[dict]]:
    """返回 (exact_title_hits, alias_hits)。"""
    nt = wlib.norm_title(title)
    if not nt:
        return [], []
    exact_hits: list[dict] = []
    alias_hits: list[dict] = []
    for e in pages:
        stem = Path(str(e.get("path") or "")).stem
        if wlib.norm_title(e.get("title") or "") == nt or wlib.norm_title(stem) == nt:
            exact_hits.append(e)
            continue
        aliases = e.get("aliases") or []
        if any(wlib.norm_title(str(a)) == nt for a in aliases if a):
            alias_hits.append(e)
    return exact_hits, alias_hits


def search_hits(title: str, summary: str, content: str = "", per_domain: int = 3) -> list[dict]:
    m = wlib.domains()
    query = " ".join(x for x in (title, summary) if x).strip()[:300]
    if not query:
        query = (content or "")[:200]
    if not query or not m:
        return []

    def one(item):
        slug, cfg = item
        try:
            d = wlib.k(
                "/wiki/search",
                {"wiki_id": cfg["wiki_id"], "query": query, "limit": per_domain * 2},
                timeout=25,
            )
        except Exception:
            return []
        out = []
        for r in (d.get("results") or [])[: per_domain * 2]:
            if Path(str(r.get("path") or "")).name in STRUCT_NAMES:
                continue
            out.append(
                {
                    "domain": slug,
                    "path": r.get("path"),
                    "title": r.get("title"),
                    "type": r.get("type"),
                    "score": round(float(r.get("score") or 0), 3),
                    "snippet": (r.get("snippet") or "")[:180],
                }
            )
            if len(out) >= per_domain:
                break
        return out

    with ThreadPoolExecutor(max_workers=8) as ex:
        chunks = list(ex.map(one, m.items()))
    rows = [r for c in chunks for r in c]
    # 分数跨域不可比：每个域最多留 3 条，再按分数粗排取前 12 条当证据
    rows.sort(key=lambda r: r["score"], reverse=True)
    return rows[:12]


def keyword_route(title: str, summary: str, content: str) -> tuple[str | None, int]:
    text = f"{title}\n{summary}\n{content[:2000]}".lower()
    best, best_hits = None, 0
    for slug, d in wlib.domains().items():
        hits = sum(1 for a in (d.get("aliases") or []) if a and a.lower() in text)
        if hits > best_hits:
            best, best_hits = slug, hits
    return (best if best_hits >= 2 else None), best_hits


def _merge_candidates(sem_cands: list[dict], bm25_hits: list[dict], limit: int = 8) -> list[dict]:
    """合并侧车语义候选与 KS BM25 命中，按 (domain, path) 去重保优。"""
    merged: dict[tuple[str, str], dict] = {}
    for c in sem_cands:
        key = (c["domain"], c["path"])
        merged[key] = dict(c)
    for h in bm25_hits:
        key = (h["domain"], h["path"])
        if key in merged:
            merged[key]["bm25_score"] = h.get("score", 0.0)
            if not merged[key].get("description") and h.get("snippet"):
                merged[key]["description"] = h["snippet"]
        else:
            merged[key] = {
                "domain": h["domain"],
                "path": h["path"],
                "title": h.get("title") or Path(str(h["path"])).stem,
                "type": h.get("type") or "",
                "topic": "",
                "description": h.get("snippet") or "",
                "score": min(0.75, round(float(h.get("score") or 0) / 10.0, 4)),
                "bm25_score": h.get("score", 0.0),
                "match_kind": "bm25",
                "exact": False,
                "alias_hit": False,
            }
    rows = list(merged.values())
    rows.sort(
        key=lambda r: (bool(r.get("exact")), bool(r.get("alias_hit")), float(r.get("score") or 0.0)),
        reverse=True,
    )
    return rows[:limit]


def route(
    title: str,
    content: str,
    summary: str = "",
    use_llm: bool = True,
    use_embeddings: bool = True,
    use_ks_search: bool = True,
    trace: dict | None = None,
    exclude: list[str] | None = None,
) -> dict:
    """返回 {"domain": slug|None, "confidence": float, "how": str, "why": str, "candidates": [...], ...}。"""
    title = (title or "").strip()
    summary = (summary or "").strip()
    content = content or ""
    if not title:
        raise ValueError("title is required")

    domains = wlib.domains()
    if exclude:
        excluded = set(exclude)
        domains = {k: v for k, v in domains.items() if k not in excluded}
    pages = semantic_index.load_pages()
    if not pages:
        try:
            topic_index.rebuild(use_embeddings=use_embeddings)
            pages = semantic_index.load_pages()
        except Exception as exc:
            wlib.log(f"router topic_index auto-rebuild failed: {type(exc).__name__}: {str(exc)[:160]}")
            pages = []

    exact, alias_hits = _exact_title_or_alias_hits(title, pages)
    exact_domains = sorted({e["domain"] for e in exact if e.get("domain") in domains})
    alias_domains = sorted({e["domain"] for e in alias_hits if e.get("domain") in domains})

    sem_cands = semantic_index.find_candidates(
        title, summary, content, top_k=8, use_embeddings=use_embeddings
    )
    hits = search_hits(title, summary, content) if use_ks_search else []
    candidates = _merge_candidates(sem_cands, hits, limit=8)
    if exclude:
        candidates = [c for c in candidates if c.get("domain") in domains]

    result = {
        "domain": None,
        "confidence": 0.0,
        "how": "unsure",
        "why": "",
        "exact_title_domains": exact_domains,
        "alias_match_domains": alias_domains,
        "hits": [{k: h[k] for k in ("domain", "title", "path", "score")} for h in hits[:8]],
        "candidates": [
            {
                "domain": c["domain"],
                "path": c["path"],
                "title": c["title"],
                "score": c.get("score", 0.0),
                "match_kind": c.get("match_kind", ""),
                "topic": c.get("topic", ""),
            }
            for c in candidates
        ],
    }

    if len(exact_domains) == 1:
        result.update(
            domain=exact_domains[0],
            confidence=1.0,
            how="title_match",
            why=f"已有同题页：{exact[0].get('title')}",
        )
        return result

    if not exact_domains and len(alias_domains) == 1:
        result.update(
            domain=alias_domains[0],
            confidence=0.98,
            how="alias_match",
            why=f"已有别名命中：{alias_hits[0].get('title')}",
        )
        return result

    llm_domain, llm_conf, llm_why = None, 0.0, ""
    if use_llm:
        spec = "\n".join(
            f"- {slug}｜{d['name']}｜{d.get('summary', '')}｜别名：{'、'.join(d.get('aliases', []))}"
            for slug, d in domains.items()
        )
        cand_lines = "\n".join(
            f"- [{c['domain']}] {c.get('title')} ({c.get('path')}) kind={c.get('match_kind')} score={c.get('score')}"
            for c in candidates
        ) or "（无命中）"
        prompt = (
            f"域清单：\n{spec}\n\n全库已有相关页候选：\n{cand_lines}\n\n"
            f"文档标题：{title}\n摘要：{summary[:400] or '（未提供）'}\n正文开头：\n{content[:900]}"
        )
        try:
            raw = wlib.llm_chat(SYSTEM, prompt, model=wlib.router_model(), max_tokens=12000, timeout=90)
            obj = wlib.parse_json_loose(raw)
            if isinstance(obj, dict):
                dd = str(obj.get("domain") or "").strip()
                try:
                    llm_conf = float(obj.get("confidence") or 0)
                except (TypeError, ValueError):
                    llm_conf = 0.0
                llm_why = str(obj.get("why") or "")[:60]
                if dd == "unsure" or dd not in domains:
                    llm_domain = None
                else:
                    llm_domain = dd
        except Exception as e:
            wlib.log(f"router llm fail: {type(e).__name__}: {str(e)[:200]}")
            if trace is not None:
                trace["llm_error"] = f"{type(e).__name__}: {str(e)[:200]}"
        if trace is not None:
            trace.update(llm_domain=llm_domain, llm_confidence=llm_conf, llm_why=llm_why)
    elif trace is not None:
        trace["llm_skipped"] = True

    if llm_domain and llm_conf >= CONF_MIN:
        result.update(domain=llm_domain, confidence=round(llm_conf, 2), how="llm", why=llm_why)
        return result

    # 多域同题/别名冲突或 LLM 低置信：按候选证据择一
    tied_domains = exact_domains or alias_domains
    if len(tied_domains) > 1:
        hit_domains = [c["domain"] for c in candidates if c["domain"] in tied_domains]
        if hit_domains:
            pick = max(set(hit_domains), key=hit_domains.count)
            result.update(domain=pick, confidence=0.6, how="title_match_multi", why="同题多域，按命中证据择一")
            return result

    # 高置信单域语义召回（无需 LLM 时或 LLM 不可用时）
    if (not use_llm or llm_domain is None) and sem_cands:
        top = sem_cands[0]
        if top["domain"] in domains and float(top.get("semantic_score") or 0.0) >= 0.85:
            result.update(
                domain=top["domain"],
                confidence=round(float(top["semantic_score"]), 2),
                how="semantic_match",
                why=f"语义高相似：{top['title'][:20]}",
            )
            return result

    if not use_llm or llm_domain is None:
        kw, n = keyword_route(title, summary, content)
        if kw and kw in domains:
            result.update(domain=kw, confidence=0.5, how="keyword", why=f"别名命中{n}")
            return result

    result["confidence"] = round(llm_conf, 2)
    result["why"] = llm_why or "无法确定归属（LLM 低置信或 unsure）"
    if llm_domain:
        result["llm_suggestion"] = {"domain": llm_domain, "confidence": round(llm_conf, 2), "why": llm_why}
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", required=True)
    ap.add_argument("--summary", default="")
    ap.add_argument("--file", default="")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--no-embed", action="store_true")
    a = ap.parse_args()
    content = Path(a.file).read_text(encoding="utf-8") if a.file else ""
    tr: dict = {}
    out = route(
        a.title,
        content,
        a.summary,
        use_llm=not a.no_llm,
        use_embeddings=not a.no_embed,
        trace=tr,
    )
    out["trace"] = tr
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
