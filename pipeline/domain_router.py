#!/usr/bin/env python3
"""domain_router.py — L1 原子记忆 → 按「域」分拣进各自的 wiki（第一档自动化）。

为什么不是改 conv2wiki.py：它把 L1 塞进固定的「个人 + 团队」两个库，越写越大。
这里改成读 domain_map.json 的域清单，让模型逐条判域，一条记忆只进一个域库。

判定原则（写死在 prompt 里）：
  - 只收「是什么」：资产 / 服务 / 仓库 / 配置事实 / 端点 / 纪律；不收操作步骤与排障过程
  - 判不出 → unsure（进 candidates，不硬塞）
  - 明显不属于现有任何域 → new:<slug>（只记录候选，**不自动建库**，等人工/第二档）

用法：
  ./domain_router.py --dry-run        只打印路由结果
  ./domain_router.py --apply          推 raw 并触发 ingest
  ./domain_router.py --apply --limit 200
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import conv2wiki as C  # noqa: E402  复用 fetch_l1 / llm_chat / log
import kb  # noqa: E402

MAP_PATH = os.environ.get("TDAI_DOMAIN_MAP") or os.path.expanduser("~/.config/tdai-wiki/domain_map.json")
STATE_PATH = os.path.expanduser("~/.config/tdai-wiki/domain_state.json")
CAND_PATH = os.path.expanduser("~/.config/tdai-wiki/candidates.json")

AGENT = os.environ.get("ROUTER_AGENT") or os.environ.get("TDAI_AGENT_ID") or ""
USER = os.environ.get("ROUTER_USER") or os.environ.get("TDAI_USER_ID") or ""
TEAM = os.environ.get("ROUTER_TEAM") or os.environ.get("TDAI_TEAM_ID") or ""
BATCH = 10   # 一次判域的条数
CHUNK = 4    # 一个源文件塞几条：>=8 条时 generate 打满 32768 思考、出不了正文

SYSTEM = """你是团队知识库的「域分类器」。给你一份域清单（域名 + 摘要 + 别名）和若干条记忆，\
把每条记忆分派到唯一一个域。

规则：
1. 只收「是什么」类事实：资产、服务、仓库、配置、端点、额度、纪律、稳定结论。
   操作步骤、排障过程、命令流水、一次性决定理由 → 不收，判 "skip"。
2. 判不准就给 "unsure"，不要硬塞。
3. 明显不属于任何现有域、但本身是「是什么」类事实 → 给 "new:<英文短slug>"（只提候选，不建库）。
4. 一条记忆只归一个域；若横跨两域，选读者最常从那里找起的那一个。

只输出 JSON：{"items":[{"id":"<记忆id>","domain":"<域名|skip|unsure|new:slug>","why":"<10字内>"}]}"""


def _text(it: dict) -> str:
    return str(it.get("content") or it.get("text") or it.get("summary") or "").strip()


def load_json(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    json.dump(data, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def route_batch(domains: dict, batch: list[dict]) -> dict:
    spec = "\n".join(
        f"- {slug}｜{d['name']}｜{d['summary']}｜别名：{'、'.join(d.get('aliases', []))}"
        for slug, d in domains.items() if d.get("wiki_id")
    )
    lines = "\n".join(f"[{i['id']}] {_text(i)[:600]}" for i in batch)
    prompt = f"域清单：\n{spec}\n\n记忆：\n{lines}"
    model = os.environ.get("ROUTER_MODEL") or "glm-5.3-flash"
    # glm-5.3 系列的思考 token 计入 max_tokens，给少了正文直接是空的（实测 4000 全被吃掉）
    raw = C.llm_chat(SYSTEM, prompt, model=model, max_tokens=12000)
    out: dict = {}
    try:
        data = C._parse_json_loose(raw)
        out = {str(it.get("id")): str(it.get("domain") or "unsure")
               for it in (data.get("items") or []) if it.get("id")}
    except Exception:
        out = {}
    if len(out) < len(batch):
        C.log(f"  批次缺 {len(batch) - len(out)} 条结果，回落关键词判定")
        for it in batch:
            if str(it.get("id")) in out:
                continue
            out[str(it.get("id"))] = keyword_route(domains, _text(it))
    return out


def keyword_route(domains: dict, text: str) -> str:
    """LLM 没给出结果时的兜底：按别名命中次数判域，0 命中给 unsure。"""
    best, best_hits = "unsure", 0
    for slug, d in domains.items():
        hits = sum(1 for a in d.get("aliases", []) if a and a.lower() in text.lower())
        if hits > best_hits:
            best, best_hits = slug, hits
    return best


def chunked(seq: list, n: int) -> list[list]:
    return [seq[i:i + n] for i in range(0, len(seq), n)] or []


def build_md(domain_cfg: dict, items: list[dict], session: str) -> str:
    day = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
    lines = [
        f"# {domain_cfg['name']} · 事实增量 {day}",
        "",
        f"> 来源：AI 助手（{AGENT}）；原始会话 {session}；采集时间 {day}。",
        "> 本文件只收「是什么」类事实（资产/服务/仓库/端点/配置/纪律），操作步骤与排障过程不在此处。",
        "",
    ]
    for it in items:
        body = _text(it).strip()
        lines.append(f"## {body.split('。')[0][:60]}")
        lines.append("")
        lines.append(body)
        lines.append("")
        lines.append(f"（来源：{AGENT} / {it.get('id')}）")
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--all", action="store_true")
    a = ap.parse_args()

    domains = {k: v for k, v in load_json(MAP_PATH, {}).items() if v.get("wiki_id")}
    if not domains:
        raise SystemExit("domain_map.json 里没有可用域（先跑 build_domains.py）")
    state = load_json(STATE_PATH, {"cursor": None})
    since = None if a.all else state.get("cursor")

    items = C.fetch_l1(AGENT, USER, TEAM, since, a.limit)
    if not items:
        C.log("L1 无新条目")
        return
    C.log(f"L1 新条目 {len(items)}（游标 {since or '全量'}）")

    routed: dict[str, list[dict]] = defaultdict(list)
    skip = unsure = 0
    candidates: list[dict] = []
    for i in range(0, len(items), BATCH):
        batch = items[i:i + BATCH]
        try:
            res = route_batch(domains, batch)
        except Exception as e:
            C.log(f"分批失败（{i}）：{e}")
            res = {}
        for it in batch:
            d = res.get(str(it.get("id")), "unsure")
            if d in domains:
                routed[d].append(it)
            elif d == "skip":
                skip += 1
            elif d.startswith("new:"):
                # 存全文（截 2000 字）：第二档建库/并入时要拿它生成页面，只留 200 字写不出内容
                candidates.append({"id": it.get("id"), "candidate": d[4:],
                                   "text": _text(it)[:2000], "created_at": it.get("created_at"),
                                   "status": "pending"})
            else:
                unsure += 1

    C.log("路由结果：" + "、".join(f"{k}={len(v)}" for k, v in sorted(routed.items())) +
          f"；skip={skip} unsure={unsure} new候选={len(candidates)}")

    if candidates:
        old = load_json(CAND_PATH, {"new_domains": []})
        old["new_domains"] = (old.get("new_domains") or []) + candidates
        old["updated_at"] = datetime.now(timezone.utc).isoformat()
        save_json(CAND_PATH, old)

    if a.dry_run or not a.apply:
        for slug, its in routed.items():
            print(f"\n=== {slug}（{len(its)} 条）===")
            print(build_md(domains[slug], its, os.environ.get("ROUTER_SESSION", "agent:main"))[:1200])
        print("\n（dry-run：未写入）")
        return

    pushed = 0
    stamp = datetime.now().strftime('%Y%m%d-%H%M')
    for slug, its in routed.items():
        cfg = domains[slug]
        # 一个文件最多 CHUNK 条：ingest 的 generate 阶段会打满 max_tokens，源太大就「未生成任何合法 wiki 页」
        files = [{"filename": f"infra-{slug}-{stamp}-{n + 1}.md",
                  "content": build_md(cfg, chunk, os.environ.get("ROUTER_SESSION", "agent:main")), "encoding": "utf8"}
                 for n, chunk in enumerate(chunked(its, CHUNK))]
        if not files:
            continue
        for i in range(0, len(files), 10):  # 413 too many files (max 10)
            kb.call("/wiki/raw/write", {"team_id": TEAM, "wiki_id": cfg["wiki_id"],
                                        "files": files[i:i + 10]}, auth=True)
        try:
            kb.call("/wiki/ingest", {"wiki_id": cfg["wiki_id"], "team_id": TEAM, "on_busy": "replace"}, auth=True)
            pushed += 1
            C.log(f"已推 {slug} → {len(files)} 个源文件，触发 ingest")
        except SystemExit as e:
            C.log(f"ingest {slug} 跳过：{e}")
        time.sleep(1)

    state["cursor"] = items[-1].get("created_at")
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    save_json(STATE_PATH, state)
    C.log(f"游标推进到 {state['cursor']}，推送域 {pushed} 个")


if __name__ == "__main__":
    main()
