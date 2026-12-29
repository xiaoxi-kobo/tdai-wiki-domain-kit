#!/usr/bin/env python3
"""domain_autocreate.py — 第二档：候选新域攒够条数后自动建库（或并进现有域）。

第一档（domain_router.py）只把判不出域的记忆记进 candidates.json，不建库。
这一档负责收口：
  - 同一 slug 累计 ≥ --min（默认 3）条才处理；
  - 先让模型判「这是不是一个真正独立的新域」：能归进现有域的一律 merge（避免近义域/重复库），
    只有现有域都装不下才 create；
  - merge → 把那批记忆按 CHUNK=4 推进现有域 raw + ingest；
  - create → /wiki/create → register（meta asset + 内核明细 + 绑 agent）→ 落 domain_map.json
    （带备份）→ 推 raw + ingest；
  - 判不准 → hold，等下批新记忆再判。

护栏（都是踩过的坑）：
  - 冻结域模式（推荐默认，TDAI_FREEZE_DOMAINS=1 或 --merge-only）：禁止自动新建物理 wiki，
    只允许 merge 并入现有大域或 hold 留待人工复核，从根源避免域数量膨胀；
  - 建库上限：每次运行最多建 --max-create 个（默认 1），防止一夜冒出一堆垃圾域；
  - 绑定默认只绑 ROUTER_AGENT：agent-fixed-asset/set 是整表替换，多绑要显式传 --bind；
  - 写 domain_map.json 前先备份成 domain_map.json.bak-<时间戳>；
  - 单源最多 CHUNK 条：源太大会「未生成任何合法 wiki 页」。

stdout 只输出事件行（前缀 AUTOCREATE），无事件时静默 —— cron no_agent 下空 stdout 不投递。
明细走 stderr / 日志文件。

用法：
  ./domain_autocreate.py --dry-run            只判不做，打印决策
  ./domain_autocreate.py --apply              执行
  ./domain_autocreate.py --apply --min 3 --max-create 1 --bind <agent-id>
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import conv2wiki as C  # noqa: E402
import domain_router as R  # noqa: E402  复用 build_md / chunked / load_json
import kb  # noqa: E402

MAP_PATH = os.environ.get("ROUTER_MAP_PATH") or R.MAP_PATH
CAND_PATH = os.environ.get("ROUTER_CAND_PATH") or R.CAND_PATH
AGENT = R.AGENT
USER = R.USER
TEAM = R.TEAM
CHUNK = R.CHUNK

MIN_COUNT = 3
MAX_CREATE = 1
MAX_JUDGE_PER_RUN = 5
DEFAULT_BIND = [AGENT]

SYSTEM = """你是团队知识库的「域治理员」。现在已有若干域，每个域只装一件事；候选主题攒够条数后才考虑建新库。

决定规则（按优先级）：
1. 候选内容属于某个现有域（哪怕只是说法不同、或只是该域的一小块、或该域 summary 已覆盖）
   → action=merge，domain=该域的 slug。典型反例：「用户画像 / 用户偏好 / 计划 / 待办」属于 personal，绝不新建。
2. 只有「是什么」类事实（资产 / 服务 / 仓库 / 端点 / 配置 / 额度 / 纪律 / 稳定结论），
   且现有域确实都装不下，才是 action=create。
3. 内容主要是操作步骤、排障过程、一次性决定、或几条之间看不出共同边界 → action=hold。
4. create 时要写出给未来分类器用的元数据：
   - name：≤12 字中文域名；
   - summary：一句话说清这个域收什么（≤120 字，不写「本库」这类废话）；
   - aliases：5–10 个检索关键词（含英文/缩写，未来分类器靠它命中）；
   - max_pages：15–30。
5. 宁可 merge 也不要建近义域。域越多注入越散，重复库比缺库更糟。

只输出 JSON：{"action":"merge|create|hold","domain":"<现有域 slug 或 空串>","name":"","summary":"","aliases":[],"max_pages":20,"why":"<20 字内>"}"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def fetch_full_texts(ids: set[str]) -> dict[str, str]:
    """按 id 从 L1 取全文（candidates 里只存了截断文本）。取不到的用截断文本兜底。"""
    want = {str(i) for i in ids if i}
    got: dict[str, str] = {}
    if not want:
        return got
    offset = 0
    for _ in range(60):  # 最多翻 6000 条，够覆盖当前体量
        try:
            page = C.core_call("/v2/atomic/query", {
                "agent_id": AGENT, "user_id": USER, "team_id": TEAM,
                "limit": 100, "offset": offset,
            })
        except Exception as e:  # 取全文失败不该阻断流程
            C.log(f"  取全文失败（offset={offset}）：{e}")
            break
        items = page.get("items") or []
        if not items:
            break
        for it in items:
            rid = str(it.get("id") or "")
            if rid in want and rid not in got:
                got[rid] = str(it.get("content") or it.get("text") or "")
        offset += len(items)
        if want <= set(got):
            break
        if len(items) < 100:
            break
    missing = want - set(got)
    if missing:
        C.log(f"  {len(missing)} 条取不到全文，用候选里的截断文本兜底")
    return got


def judge(
    domains: dict,
    slug: str,
    group: list[dict],
    texts: dict[str, str],
    *,
    merge_only: bool = False,
) -> dict:
    spec = "\n".join(
        f"- {s}｜{d.get('name')}｜{d.get('summary')}｜别名：{'、'.join(d.get('aliases') or [])}"
        for s, d in domains.items()
    )
    samples = []
    for it in group[:6]:
        t = (texts.get(str(it.get("id"))) or it.get("text") or "").strip()
        samples.append(f"[{it.get('id')}] {t[:400]}")
    prompt = (f"现有域：\n{spec}\n\n候选新域 slug：{slug}（累计 {len(group)} 条）\n\n"
              f"候选记忆样本：\n" + "\n".join(samples))
    model = os.environ.get("AUTOCREATE_MODEL") or os.environ.get("ROUTER_MODEL") or "glm-5.3"
    raw = C.llm_chat(SYSTEM, prompt, model=model, max_tokens=12000)
    try:
        data = C._parse_json_loose(raw)
    except Exception as e:
        C.log(f"  判定 JSON 解析失败：{e}｜{raw[:200]}")
        return {"action": "hold", "why": "parse_failed"}
    action = str(data.get("action") or "hold").strip().lower()
    if action not in ("merge", "create", "hold"):
        action = "hold"
    data["action"] = action
    data["domain"] = str(data.get("domain") or "").strip()
    data["name"] = str(data.get("name") or "").strip()[:12]
    data["summary"] = str(data.get("summary") or "").strip()[:240]
    data["aliases"] = [str(a).strip() for a in (data.get("aliases") or []) if str(a).strip()][:10]
    try:
        data["max_pages"] = max(10, min(60, int(data.get("max_pages") or 20)))
    except (TypeError, ValueError):
        data["max_pages"] = 20

    # 代码侧护栏只做两条硬校验（别做「别名命中就降级」这种软判断：
    # 实测 create 决策的 summary 里天然会有「端口/域名」这类词，会被误判成该并入基础设施域，
    # 反而把内容硬塞进错的域。近义判断交给 prompt，这里只拦真正的重名/重 slug）：
    #   ① slug 已在 domain_map 里 → 说明这个域已经存在，只能 merge；
    #   ② 拟用名与现有域名完全相同 → hold，等人工看。
    if slug in domains:
        data["action"] = "merge"
        data["domain"] = slug
        data["why"] = (data.get("why") or "") + "|guard:slug-exists"
    if data["action"] == "create" and data.get("name"):
        norm = lambda x: str(x or "").replace(" ", "").strip()
        if any(norm(data["name"]) == norm(d.get("name")) for d in domains.values()):
            data["action"] = "hold"
            data["why"] = (data.get("why") or "") + "|guard:dup-name"
    if data["action"] == "create" and merge_only:
        data["action"] = "hold"
        data["why"] = (data.get("why") or "") + "|guard:domains-frozen"
    if data["action"] == "merge" and data["domain"] not in domains:
        data["action"] = "hold"
    return data


def backup_map() -> None:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = f"{MAP_PATH}.bak-{stamp}"
    shutil.copy2(MAP_PATH, dst)
    C.log(f"domain_map 备份：{dst}")


def push(domain_cfg: dict, wiki_id: str, items: list[dict], slug: str, texts: dict[str, str]) -> int:
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    files = []
    for n, chunk in enumerate(R.chunked(items, CHUNK)):
        body = [{"id": it.get("id"),
                 "content": texts.get(str(it.get("id"))) or it.get("text") or "",
                 "created_at": it.get("created_at")} for it in chunk]
        files.append({"filename": f"auto-{slug}-{stamp}-{n + 1}.md",
                      "content": R.build_md(domain_cfg, body, os.environ.get("ROUTER_SESSION", "agent:main")),
                      "encoding": "utf8"})
    for i in range(0, len(files), 10):  # 单次最多 10 个文件
        kb.call("/wiki/raw/write", {"team_id": TEAM, "wiki_id": wiki_id, "files": files[i:i + 10]}, auth=True)
    data = kb.call("/wiki/ingest", {"wiki_id": wiki_id, "team_id": TEAM, "on_busy": "replace"}, auth=True)
    C.log(f"  推 {len(files)} 个源文件，ingest status={data.get('status')} queued={data.get('queued')}")
    return len(files)


def create_domain(slug: str, decision: dict, bind: list[str]) -> str:
    name = decision["name"] or slug
    wiki_id = kb.call("/wiki/create", {"team_id": TEAM, "name": name, "user_id": USER}, auth=True).get("wiki_id")
    if not wiki_id:
        raise RuntimeError("wiki/create 没回 wiki_id")
    C.log(f"  已建库 {wiki_id}（{name}）")
    ns = argparse.Namespace(wiki_id=wiki_id, user=USER, summary=decision["summary"] or None,
                            description=(decision["summary"] or name), bind=bind, team=TEAM)
    kb.cmd_register(ns)  # meta asset + /v3/knowledge/create + 绑 agent，内部已做「先查后建」
    return wiki_id


def verify_created(wiki_id: str, bind: list[str]) -> bool:
    info = kb.call("/wiki/get", {"wiki_id": wiki_id}, auth=False)
    C.log(f"  验收 {wiki_id}: status={info.get('status')} pages={info.get('page_count')}")
    ok = True
    if info.get("name") is None:
        ok = False
        C.log("  验收失败：/wiki/get 拿不到 name")
    for agent in bind:
        got = kb.meta_call("/v3/meta/agent-fixed-asset/list-with-detail", {
            "agent_id": agent, "page": 1, "page_size": 100, "asset_types": ["llm_wiki"],
        })
        ids = [i.get("asset_id") for i in (got.get("items") or [])]
        if wiki_id not in ids:
            ok = False
            C.log(f"  验收失败：{agent} 的 llm_wiki 绑定里没有 {wiki_id}（现有 {len(ids)} 个）")
        else:
            C.log(f"  绑定验收通过：{agent} 共 {len(ids)} 个 llm_wiki")
    return ok


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--min", type=int, default=MIN_COUNT)
    ap.add_argument("--max-create", type=int, default=MAX_CREATE)
    ap.add_argument("--max-judge", type=int, default=MAX_JUDGE_PER_RUN)
    ap.add_argument("--bind", nargs="*", default=DEFAULT_BIND)
    ap.add_argument(
        "--merge-only",
        action="store_true",
        default=os.environ.get("TDAI_FREEZE_DOMAINS", "1").strip().lower() in ("1", "true", "yes", "on"),
        help="冻结物理域：禁止 create 新库，仅允许 merge 到现有域或 hold（默认由 TDAI_FREEZE_DOMAINS=1 开启）",
    )
    ap.add_argument("--allow-create", action="store_true", help="显式解除冻结，允许新建物理域")
    a = ap.parse_args()
    merge_only = bool(a.merge_only and not a.allow_create)

    domains = {k: v for k, v in R.load_json(MAP_PATH, {}).items() if v.get("wiki_id")}
    cand: dict = R.load_json(CAND_PATH, {"new_domains": []})
    entries = cand.get("new_domains") or []
    if not entries:
        C.log("candidates 为空")
        return

    # 活跃条目 = 还没被 promote/merge 的；hold 的留在池子里，有新条目时再判
    active = [e for e in entries if e.get("status") in (None, "pending", "hold")]
    groups: dict[str, list[dict]] = {}
    for e in active:
        slug = str(e.get("candidate") or "").strip().lower()
        if slug:
            groups.setdefault(slug, []).append(e)

    todo = [(s, g) for s, g in groups.items()
            if len(g) >= a.min and any(e.get("status") in (None, "pending") or not e.get("decided_at") for e in g)]
    todo.sort(key=lambda x: -len(x[1]))
    if not todo:
        C.log(f"没有够数的新域候选（门槛 {a.min} 条）")
        return
    C.log("待判候选：" + "、".join(f"{s}={len(g)}" for s, g in todo[:a.max_judge]))

    texts = fetch_full_texts({str(e.get("id")) for _, g in todo[:a.max_judge] for e in g})
    created = 0
    events: list[str] = []

    for slug, group in todo[:a.max_judge]:
        C.log(f"\n== {slug}（{len(group)} 条）==")
        try:
            decision = judge(domains, slug, group, texts, merge_only=merge_only)
        except Exception as e:
            C.log(f"  判定失败：{e}")
            continue
        C.log(f"  决策：{decision['action']} domain={decision.get('domain')} "
              f"name={decision.get('name')} why={decision.get('why')}")

        if decision["action"] == "hold" or (a.dry_run and decision["action"] == "create" and created >= a.max_create):
            for e in group:
                e["status"] = "hold"
                e["decided_at"] = now_iso()
                e["decided_action"] = "hold"
                e["reason"] = decision.get("why") or ""
            continue

        if decision["action"] == "merge":
            target = decision["domain"]
            cfg = domains[target]
            C.log(f"  → 并入 {target}（{cfg.get('name')}）")
            if not a.dry_run:
                n = push(cfg, cfg["wiki_id"], group, slug, texts)
                for e in group:
                    e["status"] = "merged"
                    e["decided_at"] = now_iso()
                    e["decided_action"] = "merge"
                    e["target_wiki"] = cfg["wiki_id"]
                    e["reason"] = decision.get("why") or ""
                events.append(f"AUTOCREATE 合并：候选 {slug} {len(group)} 条 → {cfg.get('name')}({target})，{n} 个源待 ingest")
            continue

        # create
        if created >= a.max_create:
            C.log("  本次建库已达上限，留到下次")
            for e in group:
                e["status"] = "hold"
                e["decided_at"] = now_iso()
                e["decided_action"] = "hold"
                e["reason"] = "cap"
            continue
        if a.dry_run:
            events.append(f"AUTOCREATE [dry-run] 将建库 {slug}（{decision['name']}，{len(group)} 条）")
            continue

        try:
            wiki_id = create_domain(slug, decision, a.bind)
        except Exception as e:
            C.log(f"  建库失败：{e}")
            events.append(f"AUTOCREATE 建库失败：{slug}｜{e}")
            continue

        domain_cfg = {
            "wiki_id": wiki_id, "name": decision["name"] or slug,
            "summary": decision["summary"] or f"{decision['name'] or slug}域知识库",
            "bind": a.bind, "max_pages": decision["max_pages"],
            "aliases": decision["aliases"] or [slug],
        }
        domains[slug] = domain_cfg
        backup_map()
        mp = R.load_json(MAP_PATH, {})
        mp[slug] = domain_cfg
        R.save_json(MAP_PATH, mp)
        C.log(f"  domain_map 新增 {slug} → {wiki_id}")

        n = push(domain_cfg, wiki_id, group, slug, texts)
        for e in group:
            e["status"] = "promoted"
            e["decided_at"] = now_iso()
            e["decided_action"] = "create"
            e["wiki_id"] = wiki_id
            e["reason"] = decision.get("why") or ""
        created += 1

        ok = verify_created(wiki_id, a.bind)
        events.append(f"AUTOCREATE 建域：{decision['name']}（{slug} / {wiki_id}），迁入 {len(group)} 条、{n} 个源，"
                      f"{'验收通过' if ok else '验收未通过（看日志）'}")

    if not a.dry_run:
        cand["new_domains"] = entries
        cand["updated_at"] = now_iso()
        R.save_json(CAND_PATH, cand)

    for line in events:
        print(line)
    if not events:
        C.log("本次无建库/合并动作")


if __name__ == "__main__":
    main()
