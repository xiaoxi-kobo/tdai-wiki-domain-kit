#!/usr/bin/env python3
"""domain_router.py — L1 原子记忆 → 统一写入网关（与 MCP wiki_write 共用同一套路由、防重与事务编译）。

升级后的核心设计：
  1. 过滤阶段：先过滤掉操作步骤/排障流水/寒暄（skip / howto），只保留「是什么」类稳定事实，
     同时为每条事实提炼简短标题与逻辑专题提示；
  2. 统一路由：直接调用 mcp/router.py（与 MCP wiki_write 共用同一套精确标题/别名 → 语义侧车 →
     跨域 BM25 → LLM → 别名>=2 兜底），彻底消除 L1 与 MCP 两套判域不一致的问题；
  3. 统一写入与防重：按每域 CHUNK=4 打包后经 mcp/gateway.py 写入 raw，自动注入 Merge Hint，
     引导底层混元 4-Flash 优先合并更新已有页面；
  4. 事务编译：默认拉起脱离终端的 mcp/xchain.py（快照→ingest→QA→失败回滚→刷侧车索引），
     不再裸调无保护的 /wiki/ingest；也可用 --no-compile 交给定时 compile_pending.py 收口；
  5. 冻结物理域保护：TDAI_FREEZE_DOMAINS=1（默认）时，判不准的条目统一进共享 inbox，不触发新域候选裂变。

用法：
  ./domain_router.py --dry-run
  ./domain_router.py --apply [--no-compile] [--limit 200]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PIPE_DIR = Path(__file__).resolve().parent
MCP_DIR = Path(os.environ.get("TDAI_MCP_DIR") or (PIPE_DIR.parent / "mcp"))
for p in (str(PIPE_DIR), str(MCP_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import conv2wiki as C  # noqa: E402
import gateway  # noqa: E402
import router as mcp_router  # noqa: E402
import wlib  # noqa: E402

MAP_PATH = os.environ.get("TDAI_DOMAIN_MAP") or os.path.expanduser("~/.config/tdai-wiki/domain_map.json")
STATE_PATH = os.environ.get("TDAI_ROUTER_STATE") or os.path.expanduser("~/.config/tdai-wiki/domain_state.json")
CAND_PATH = os.environ.get("ROUTER_CAND_PATH") or os.path.expanduser("~/.config/tdai-wiki/candidates.json")

AGENT = os.environ.get("ROUTER_AGENT") or os.environ.get("TDAI_AGENT_ID") or ""
USER = os.environ.get("ROUTER_USER") or os.environ.get("TDAI_USER_ID") or ""
TEAM = os.environ.get("ROUTER_TEAM") or os.environ.get("TDAI_TEAM_ID") or ""
AGENT_LABEL = os.environ.get("DEFAULT_AGENT_LABEL") or AGENT or "assistant"
BATCH = 10
CHUNK = 4
PERSONAL_DOMAIN = "personal"

FILTER_SYSTEM = """你是知识库 L1 事实过滤器。给你若干条原子记忆，判断每条是否属于值得沉淀进 Wiki 的「是什么」类事实。

规则：
1. keep = 「是什么」类稳定事实：资产、服务、仓库、配置、端口/域名、架构决策、额度、纪律、稳定结论。
   若为 keep，同时给出一个精炼标题 title（≤20字，尽量复用实体名/服务名）和简短摘要 summary（≤40字）。
2. skip = 操作步骤、排障流水、临时命令、寒暄、无信息量、一次性过程。

只输出 JSON：
{"items":[{"id":"<记忆id>","decision":"keep|skip","title":"<实体或主题标题>","summary":"<一句话摘要>","why":"<10字内>"}]}"""


def _text(it: dict) -> str:
    return str(it.get("content") or it.get("text") or it.get("summary") or "").strip()


def load_json(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _fallback_title(text: str) -> str:
    first = text.splitlines()[0].split("。")[0].strip()
    return first[:40] or "未命名事实"


def filter_fact_batch(batch: list[dict], *, use_llm: bool = True) -> dict[str, dict[str, str]]:
    """一批 L1 记忆 → {id: {decision, title, summary, why}}。LLM 失败时保守 keep 以防漏记。"""
    if not use_llm:
        return {
            str(it.get("id")): {
                "decision": "keep",
                "title": _fallback_title(_text(it)),
                "summary": _text(it)[:80],
                "why": "no_llm",
            }
            for it in batch
        }

    lines = "\n".join(f"[{i.get('id')}] {_text(i)[:600]}" for i in batch)
    model = wlib.router_model()
    out: dict[str, dict[str, str]] = {}
    try:
        raw = C.llm_chat(FILTER_SYSTEM, f"记忆：\n{lines}", model=model, max_tokens=12000)
        data = wlib.parse_json_loose(raw)
        for row in data.get("items") or []:
            rid = str(row.get("id") or "").strip()
            if not rid:
                continue
            dec = str(row.get("decision") or "keep").strip().lower()
            out[rid] = {
                "decision": "skip" if dec == "skip" else "keep",
                "title": str(row.get("title") or "").strip(),
                "summary": str(row.get("summary") or "").strip(),
                "why": str(row.get("why") or "")[:40],
            }
    except Exception as exc:
        C.log(f"  L1 过滤 LLM 失败，回落默认保留：{type(exc).__name__}: {str(exc)[:180]}")

    for it in batch:
        rid = str(it.get("id"))
        if rid not in out:
            t = _text(it)
            out[rid] = {"decision": "keep", "title": _fallback_title(t), "summary": t[:80], "why": "fallback"}
        elif not out[rid].get("title"):
            out[rid]["title"] = _fallback_title(_text(it))
    return out


def chunked(seq: list, n: int) -> list[list]:
    return [seq[i: i + n] for i in range(0, len(seq), n)] or []


def build_md(domain_cfg: dict, items: list[dict], session: str) -> str:
    day = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
    lines = [
        f"# {domain_cfg['name']} · 事实增量 {day}",
        "",
        f"> 来源：{AGENT_LABEL}（{AGENT or 'l1-agent'}）；原始会话 {session}；采集时间 {day}。",
        "> 本文件只收「是什么」类事实（资产/服务/仓库/端点/配置/纪律），操作步骤与排障过程不在此处。",
        "",
    ]
    for it in items:
        body = _text(it).strip()
        heading = (it.get("_title") or _fallback_title(body))[:60]
        lines.append(f"## {heading}")
        lines.append("")
        lines.append(body)
        lines.append("")
        lines.append(f"（来源：{AGENT_LABEL} / {it.get('id')}）")
        lines.append("")
    return "\n".join(lines)


def _sync_wlib_env() -> None:
    """确保共享的 wlib 使用与当前 pipeline 一致的域注册表与团队/用户 ID。"""
    wlib.DOMAIN_MAP = Path(MAP_PATH)
    if TEAM:
        wlib.TEAM = TEAM
    if USER:
        wlib.USER = USER


def trigger_transactional_compile() -> bool:
    """脱离终端拉起 mcp/xchain.py，串行对所有 uploaded 域执行事务编译（快照→ingest→QA→失败回滚）。"""
    xchain = MCP_DIR / "xchain.py"
    if not xchain.is_file():
        C.log(f"未找到 {xchain}，请由 compile_pending.py 定时编译")
        return False
    wlib._touch_dirs()
    log_path = MCP_DIR / "compile_tx_worker.log"
    lf = open(log_path, "a", encoding="utf-8")
    try:
        subprocess.Popen(
            [sys.executable, str(xchain)],
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=lf,
            start_new_session=True,
            cwd=str(MCP_DIR),
        )
        return True
    finally:
        lf.close()


def route_l1_items(
    items: list[dict[str, Any]],
    *,
    use_llm: bool = True,
    use_embeddings: bool = True,
    use_ks_search: bool = True,
) -> dict[str, Any]:
    """过滤 + 统一路由一批 L1 记忆，返回 {routed, unsure_items, skipped}（纯逻辑，便于单测）。"""
    _sync_wlib_env()
    routed: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unsure_items: list[dict[str, Any]] = []
    personal_items: list[dict[str, Any]] = []
    skipped = 0

    for i in range(0, len(items), BATCH):
        batch = items[i: i + BATCH]
        filtered = filter_fact_batch(batch, use_llm=use_llm)
        for it in batch:
            rid = str(it.get("id"))
            meta = filtered.get(rid) or {"decision": "keep", "title": _fallback_title(_text(it)), "summary": ""}
            if meta.get("decision") == "skip":
                skipped += 1
                continue
            title = meta.get("title") or _fallback_title(_text(it))
            summary = meta.get("summary") or _text(it)[:120]
            body = _text(it)
            tr: dict[str, Any] = {}
            r = mcp_router.route(
                title,
                body,
                summary,
                use_llm=use_llm,
                use_embeddings=use_embeddings,
                use_ks_search=use_ks_search,
                trace=tr,
            )
            enriched = dict(it, _title=title, _summary=summary, _route=r, _trace=tr)
            if r.get("domain") == PERSONAL_DOMAIN:
                # personal 域由 conv2wiki 个人侧原路径（raw/write + ingest）维护，团队网关不写；
                # 不从候选里删 personal——否则 LLM 会被迫把它塞进某个共享域。
                personal_items.append(enriched)
            elif r.get("domain"):
                routed[r["domain"]].append(enriched)
            else:
                unsure_items.append(enriched)

    return {"routed": dict(routed), "unsure_items": unsure_items, "personal_items": personal_items,
            "skipped": skipped}


def main() -> int:
    ap = argparse.ArgumentParser(description="Unified L1 -> Wiki domain router")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--no-embed", action="store_true")
    ap.add_argument("--no-compile", action="store_true", help="只写 raw，不立即拉起 xchain（交给定时 compile_pending）")
    a = ap.parse_args()

    _sync_wlib_env()
    domains = {k: v for k, v in load_json(MAP_PATH, {}).items() if v.get("wiki_id")}
    if not domains:
        raise SystemExit("domain_map.json 里没有可用域")

    state = load_json(STATE_PATH, {"cursor": None})
    since = None if a.all else state.get("cursor")
    items = C.fetch_l1(AGENT, USER, TEAM, since, a.limit)
    if not items:
        C.log("L1 无新条目")
        return 0
    C.log(f"L1 新条目 {len(items)}（游标 {since or '全量'}）")

    res = route_l1_items(items, use_llm=not a.no_llm, use_embeddings=not a.no_embed)
    routed = res["routed"]
    unsure_items = res["unsure_items"]
    personal_items = res.get("personal_items") or []
    skipped = res["skipped"]
    C.log(
        "统一路由结果："
        + ("、".join(f"{k}={len(v)}" for k, v in sorted(routed.items())) or "无")
        + f"；skip={skipped} unsure={len(unsure_items)} personal跳过={len(personal_items)}"
    )
    if personal_items:
        C.log("  ↓ 以下判到 personal 域，团队网关不写（留给 conv2wiki 个人侧原路径）：")
        for it in personal_items[:10]:
            C.log(f"    - [{it.get('id')}] {it.get('_title')}")

    session = os.environ.get("ROUTER_SESSION", "agent:main")
    if a.dry_run or not a.apply:
        for slug, its in routed.items():
            print(f"\n=== {slug}（{len(its)} 条）===")
            print(build_md(domains[slug], its, session)[:1200])
        if unsure_items:
            print(f"\n=== unsure -> inbox（{len(unsure_items)} 条）===")
            for u in unsure_items[:10]:
                print(f"  - [{u.get('id')}] {u.get('_title')} ({(u.get('_route') or {}).get('why')})")
        print("\n（dry-run：未写入）")
        return 0

    # 1) 判不准条目：冻结模式下统一落共享 inbox；未冻结时仍记 candidates 兼容旧流程
    frozen = wlib.freeze_domains_enabled()
    if unsure_items:
        for u in unsure_items:
            gateway._save_to_inbox(
                title=u.get("_title") or _fallback_title(_text(u)),
                summary=u.get("_summary") or "",
                author=AGENT_LABEL,
                content=_text(u),
                route_result=u.get("_route") or {},
                trace=u.get("_trace") or {},
                source_kind="l1",
            )
        if not frozen:
            old = load_json(CAND_PATH, {"new_domains": []})
            extra = [
                {
                    "id": u.get("id"),
                    "candidate": wlib.slugify(u.get("_title") or "unsure", 30) or "unsure",
                    "text": _text(u)[:2000],
                    "created_at": u.get("created_at"),
                    "status": "pending",
                }
                for u in unsure_items
            ]
            old["new_domains"] = (old.get("new_domains") or []) + extra
            old["updated_at"] = datetime.now(timezone.utc).isoformat()
            save_json(CAND_PATH, old)

    # 2) 按域分片（每片 ≤ CHUNK 条），全部经统一 gateway 写入 raw（自动注入 Merge Hint + 审计）
    pushed_domains = 0
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    for slug, its in routed.items():
        cfg = domains[slug]
        chunks = chunked(its, CHUNK)
        for n, ch in enumerate(chunks):
            chunk_title = " / ".join(x.get("_title") or "" for x in ch if x.get("_title"))[:80] or cfg["name"]
            chunk_summary = "；".join(x.get("_summary") or "" for x in ch if x.get("_summary"))[:300]
            md = build_md(cfg, ch, session)
            fn = f"l1-{slug}-{stamp}-{n + 1}.md"
            idemp = f"l1:{slug}:{'-'.join(str(x.get('id')) for x in ch)}"
            gateway.write_document(
                title=chunk_title,
                content=md,
                author=AGENT_LABEL,
                summary=chunk_summary,
                domain=slug,
                filename=fn,
                source_kind="l1",
                idempotency_key=idemp,
                use_llm=False,
                use_embeddings=not a.no_embed,
                use_ks_search=False,
            )
        pushed_domains += 1
        C.log(f"已通过统一网关推 {slug} → {len(chunks)} 个源文件（含 Merge Hint）")

    # 3) 走事务编译链（xchain → xworker 快照/QA/回滚），告别无保护裸 ingest
    if pushed_domains and not a.no_compile:
        ok = trigger_transactional_compile()
        C.log(f"已触发事务编译链 xchain（ok={ok}）")

    state["cursor"] = items[-1].get("created_at")
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    save_json(STATE_PATH, state)
    C.log(f"游标推进到 {state['cursor']}，推送域 {pushed_domains} 个，inbox {len(unsure_items)} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
