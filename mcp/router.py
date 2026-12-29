#!/usr/bin/env python3
"""router.py — 写方不给域时，系统判域（MCP wiki_write 的落地路由）。

流程（单一防线，不要跳步）：
  1) 全局主题目录查同题：标题归一化后命中已有页 → 该域是最强信号（同题必须同域）。
  2) 跨全部域 BM25 检索：把已有相关页当「同主题证据」喂给分类器。
  3) LLM 分类（glm-5.3-flash）：只准选一个域或 unsure，输出带 confidence。
  4) 低置信 / unsure → 返回 None（调用方写进本地 inbox，不硬塞进域）。
  5) LLM 挂了 → 别名关键词兜底（命中>=2 才敢落域）。

只判域，不写盘。审计由调用方记。
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import topic_index
import wlib

CONF_MIN = 0.45
STRUCT_NAMES = {"index.md", "log.md", "purpose.md", "schema.md", "overview.md"}

SYSTEM = """你是团队知识库的「域路由器」。给你全部域的清单、跨域检索命中、一篇待写入文档的标题/摘要/正文开头，
判断这篇文档应该进入哪个域。

规则：
1. 只能选清单里的一个域，或 "unsure"。
2. 若命中里有同题/同主题的已有页面，优先选它所在的域（同主题必须同域）。
3. 一篇文档只进一个域；横跨两域时，选读者最可能先去找的那个域。
4. 确实不属于任何现有域 → "unsure"，不要硬塞。

只输出 JSON：{"domain":"<slug|unsure>","confidence":0.0~1.0,"why":"10字内"}"""


def _exact_title_domains(title: str, entries: list[dict]) -> list[dict]:
    nt = wlib.norm_title(title)
    if not nt:
        return []
    hits = []
    for e in entries:
        stem = Path(e.get("path") or "").stem
        if wlib.norm_title(e.get("title") or "") == nt or wlib.norm_title(stem) == nt:
            hits.append(e)
    return hits


def search_hits(title: str, summary: str, content: str = "", per_domain: int = 3) -> list[dict]:
    m = wlib.domains()
    query = " ".join(x for x in (title, summary) if x).strip()[:300]
    if not query:
        query = (content or "")[:200]

    def one(item):
        slug, cfg = item
        try:
            d = wlib.k(
                "/wiki/search", {"wiki_id": cfg["wiki_id"], "query": query, "limit": per_domain * 2}, timeout=25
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


def route(title: str, content: str, summary: str = "", use_llm: bool = True, trace: dict | None = None) -> dict:
    """返回 {"domain": slug|None, "confidence": float, "how": str, "why": str, ...}；domain=None 表示 unsure。"""
    title = (title or "").strip()
    summary = (summary or "").strip()
    content = content or ""
    if not title:
        raise ValueError("title is required")

    data = topic_index.load()
    entries = data.get("pages") or []
    if not entries:
        entries = topic_index.rebuild().get("pages", [])

    exact = _exact_title_domains(title, entries)
    exact_domains = sorted({e["domain"] for e in exact})
    hits = search_hits(title, summary, content)

    result = {
        "domain": None,
        "confidence": 0.0,
        "how": "unsure",
        "why": "",
        "exact_title_domains": exact_domains,
        "hits": [{k: h[k] for k in ("domain", "title", "path", "score")} for h in hits[:8]],
    }

    domains = wlib.domains()
    if len(exact_domains) == 1:
        # 同题已有页：直接进那个域（同题同域是硬规则，不必再问模型）
        result.update(domain=exact_domains[0], confidence=1.0, how="title_match",
                      why=f"已有同题页：{exact[0].get('title')}")
        return result

    llm_domain, llm_conf, llm_why = None, 0.0, ""
    if use_llm:
        spec = "\n".join(
            f"- {slug}｜{d['name']}｜{d.get('summary','')}｜别名：{'、'.join(d.get('aliases', []))}"
            for slug, d in domains.items()
        )
        hit_lines = "\n".join(
            f"- [{h['domain']}] {h.get('title')} ({h.get('path')}) score={h.get('score')}" for h in hits
        ) or "（无命中）"
        prompt = (
            f"域清单：\n{spec}\n\n跨域检索命中：\n{hit_lines}\n\n"
            f"文档标题：{title}\n摘要：{summary[:400] or '（未提供）'}\n正文开头：\n{content[:900]}"
        )
        try:
            raw = wlib.llm_chat(SYSTEM, prompt, model="glm-5.3-flash", max_tokens=12000, timeout=90)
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
        except Exception as e:  # LLM 挂了或输出不合法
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

    # 多域同题（历史重复）或 LLM 低置信：让命中证据帮忙选一个——命中最集中的精确同题域
    if len(exact_domains) > 1:
        hit_domains = [h["domain"] for h in hits if h["domain"] in exact_domains]
        if hit_domains:
            pick = max(set(hit_domains), key=hit_domains.count)
            result.update(domain=pick, confidence=0.6, how="title_match_multi", why="同题多域，按检索命中择一")
            return result

    if not use_llm or llm_domain is None:
        kw, n = keyword_route(title, summary, content)
        if kw:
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
    a = ap.parse_args()
    content = Path(a.file).read_text(encoding="utf-8") if a.file else ""
    tr: dict = {}
    out = route(a.title, content, a.summary, use_llm=not a.no_llm, trace=tr)
    out["trace"] = tr
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
