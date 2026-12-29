#!/usr/bin/env python3
"""wiki_split.py — 按新域切分 wiki：建新库 / 搬页 / 改结构 / 登记绑定 / 更新 domain_map。

背景：ingest 每次都会从源里抽新页，域库页数迟早超过 max_pages；域一杂（模型+编译+打标混一库）
BM25 命中就变差。本脚本把「域重切」变成一次可复现的操作：

  plan JSON =
    {
      "domains": {
         "<slug>": {"name","summary","aliases":[...],"max_pages":N,"bind":[agent...],
                    "wiki_id": "<existing wiki id；新建则省略>",
                    "overview": "<可选的 overview.md 正文>"}
      },
      "rename": {"<old slug>": "<new slug>"},          # domain_map 里改名的旧库（沿用 wiki_id）
      "assign": {"<origin slug>|<path>": "<target slug>"}  # 不写 = 留在原位（按 rename 默认）
    }

做的事：
  1. 新建 wiki（/wiki/create）并 register（meta asset + kernel knowledge + bind；复用 kb.py 的同一套逻辑）
  2. 逐页 page/write 到目标库 → 回读校验 → 才 page/rm 原库（分批 ≤20）
  3. 新库触发一次 0 源 ingest 让它变 ready 并重建 index.md；补 overview/purpose/schema
  4. 刷新每个库的 name/summary（KS /wiki/update-meta + kernel /v3/knowledge/update + meta asset）
  5. 重写 domain_map.json（先备份）并回读体检

用法：
  ./wiki_split.py --plan split_plan.json --dry-run     # 只打印计划（不调写接口）
  ./wiki_split.py --plan split_plan.json --apply
可重入：建库/搬页进度记在 ~/.config/tdai-wiki/split_state.json，中断后重跑续上。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kb  # noqa: E402

TEAM = os.environ.get("ROUTER_TEAM") or os.environ.get("TDAI_TEAM_ID") or ""
USER = os.environ.get("ROUTER_USER") or os.environ.get("TDAI_USER_ID") or ""
MAP_PATH = os.environ.get("TDAI_DOMAIN_MAP") or os.path.expanduser("~/.config/tdai-wiki/domain_map.json")
STATE_PATH = os.path.expanduser("~/.config/tdai-wiki/split_state.json")
BACKUP_DIR = os.environ.get("TDAI_BACKUP_DIR") or os.path.expanduser("~/backups/wiki-split")
CONTAINER = os.environ.get("TDAI_CONTAINER", "tdai-memory-hub")
CONTAINER_ROOT = f"/data/knowledge/default/{TEAM}"
MAX_SUMMARY = 250


# ── API helpers ──────────────────────────────────────────────────────────────
def list_pages(wid: str) -> list[dict]:
    return kb.call("/wiki/page/ls", {"wiki_id": wid}, auth=False).get("items") or []


def read_pages(wid: str, refs: list[str]) -> dict[str, str]:
    out = {}
    for i in range(0, len(refs), 20):
        d = kb.call("/wiki/page/read", {"wiki_id": wid, "refs": refs[i:i + 20]}, auth=False)
        for it in d.get("items") or []:
            if not it.get("not_found"):
                out[it["ref"]] = it.get("content") or ""
    return out


def write_pages(wid: str, items: list[tuple[str, str]]) -> None:
    for i in range(0, len(items), 20):
        chunk = items[i:i + 20]
        kb.call("/wiki/page/write", {"team_id": TEAM, "wiki_id": wid,
                                     "pages": [{"ref": r, "content": c} for r, c in chunk]}, auth=True)


def rm_pages(wid: str, refs: list[str]) -> None:
    for i in range(0, len(refs), 20):
        kb.call("/wiki/page/rm", {"team_id": TEAM, "wiki_id": wid, "refs": refs[i:i + 20]}, auth=True)


def wiki_get(wid: str) -> dict:
    return kb.call("/wiki/get", {"wiki_id": wid}, auth=False)


def wait_ready(wid: str, timeout: int = 300) -> dict:
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        st = wiki_get(wid)
        cur = (st.get("status"), st.get("internal_status"), st.get("page_count"))
        if cur != last:
            print(f"    [wait] {wid} {cur}")
            last = cur
        if st.get("status") in ("ready", "failed", "error"):
            return st
        time.sleep(5)
    return wiki_get(wid)


def docker_write(wid: str, rel: str, content: str) -> None:
    """写结构性文件（index/schema/purpose 走不了 page/write）。rel 形如 wiki/overview.md"""
    path = f"{CONTAINER_ROOT}/{wid}/{rel}"
    subprocess.run(["sudo", "docker", "exec", "-i", CONTAINER, "sh", "-c", f"cat > {path}"],
                   input=content.encode(), check=True)


def docker_read(wid: str, rel: str) -> str:
    path = f"{CONTAINER_ROOT}/{wid}/{rel}"
    r = subprocess.run(["sudo", "docker", "exec", CONTAINER, "cat", path],
                       capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


# ── meta registration (same contract as kb.py register) ──────────────────────
def bind_wiki(agent: str, wid: str) -> None:
    cur = kb._list_bindings(agent)
    before = len(cur)
    bindings = [{"asset_id": i.get("asset_id"), "asset_type": i.get("asset_type"), "created_by": USER}
                for i in cur if i.get("asset_id") and i.get("asset_id") != wid]
    bindings.append({"asset_id": wid, "asset_type": "llm_wiki", "created_by": USER})
    kb.meta_call("/v3/meta/agent-fixed-asset/set", {"agent_id": agent, "bindings": bindings})
    after = kb._list_bindings(agent)
    if len(after) < before:
        raise SystemExit(f"绑定被截断：{agent} 原 {before} → {len(after)}")
    if not any(i.get("asset_id") == wid for i in after):
        raise SystemExit(f"绑定未生效：{agent} 缺 {wid}")
    print(f"    已绑 {agent}（{before}→{len(after)} 条）")


def register_wiki(wid: str, name: str, summary: str, bind: list[str]) -> None:
    detail = wiki_get(wid)
    service_url = detail.get("service_url")
    if not service_url:
        raise SystemExit(f"{wid} 缺 service_url")
    try:
        existing = kb.meta_call("/v3/meta/asset/get", {"asset_id": wid})
    except SystemExit:
        existing = None
    if existing:
        kb.meta_call("/v3/meta/asset/update", {"asset_id": wid, "name": name,
                                               "description": summary, "status": "approved"})
    else:
        kb.meta_call("/v3/meta/asset/create", {
            "asset_id": wid, "team_id": TEAM, "asset_type": "llm_wiki", "name": name,
            "owner_user_id": USER, "source_type": "manual", "description": summary,
            "status": "approved",
        })
    try:
        kb.meta_call("/v3/knowledge/create", {
            "knowledge_id": wid, "type": "wiki", "service_url": service_url, "name": name,
            "summary": summary[:MAX_SUMMARY], "team_id": TEAM, "user_id": USER,
        })
        kb.meta_call("/v3/knowledge/update", {"knowledge_id": wid, "name": name,
                                              "summary": summary[:MAX_SUMMARY], "service_url": service_url})
    except SystemExit as e:
        msg = str(e)
        if "already exists" in msg or "exists" in msg.lower():
            kb.meta_call("/v3/knowledge/update", {"knowledge_id": wid, "name": name,
                                                  "summary": summary[:MAX_SUMMARY], "service_url": service_url})
        else:
            raise
    for ag in bind:
        bind_wiki(ag, wid)


def update_meta(wid: str, name: str, summary: str) -> None:
    kb.call("/wiki/update-meta", {"wiki_id": wid, "name": name, "summary": summary[:MAX_SUMMARY]}, auth=True)
    kb.meta_call("/v3/knowledge/update", {"knowledge_id": wid, "name": name,
                                          "summary": summary[:MAX_SUMMARY]})
    try:
        kb.meta_call("/v3/meta/asset/update", {"asset_id": wid, "name": name, "description": summary})
    except SystemExit as e:
        print(f"    [warn] asset update {wid}: {e}")


# ── index.md render (mirror of ingest-v2/index-builder.ts renderIndex) ──────
GROUP_ORDER = [("source", "Sources"), ("entity", "Entities"), ("concept", "Concepts"),
               ("comparison", "Comparisons"), ("synthesis", "Synthesis")]
STRUCTURAL = {"index.md", "schema.md", "purpose.md", "log.md", "overview.md"}


def render_index(pages: list[dict]) -> str:
    by = defaultdict(list)
    for p in pages:
        rel = p["path"]
        if rel.startswith("wiki/"):
            rel = rel[5:]
        if rel in STRUCTURAL:
            continue
        by[(p.get("type") or "")].append((p.get("title") or rel[:-3], rel,
                                          p.get("description") or ""))
    out = ["# Index", ""]
    done = set()
    for typ, heading in GROUP_ORDER:
        items = by.get(typ)
        if not items:
            continue
        done.add(typ)
        out += [f"## {heading}", ""]
        for t, rel, d in sorted(items, key=lambda x: x[0]):
            out.append(f"* [{t}](/wiki/{rel})" + (f" - {d}" if d else ""))
        out.append("")
    for typ in sorted(t for t in by if t not in done):
        items = by[typ]
        out += [f"## {typ.capitalize()}", ""]
        for t, rel, d in sorted(items, key=lambda x: x[0]):
            out.append(f"* [{t}](/wiki/{rel})" + (f" - {d}" if d else ""))
        out.append("")
    return "\n".join(out).rstrip() + "\n"


# ── main ─────────────────────────────────────────────────────────────────────
def load_state() -> dict:
    try:
        return json.load(open(STATE_PATH))
    except Exception:
        return {"created": {}, "moved": []}


def save_state(st: dict) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    json.dump(st, open(tmp, "w"), ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    plan = json.load(open(a.plan, encoding="utf-8"))
    old_map = json.load(open(MAP_PATH, encoding="utf-8"))
    rename = plan.get("rename") or {}
    assign = plan.get("assign") or {}
    domains: dict = plan["domains"]
    state = load_state()
    state.setdefault("moved", [])
    moved = set(state["moved"])

    # 旧 slug → 新 slug 默认归属（未改名就是自己）
    def def_target(old: str) -> str:
        return rename.get(old, old)

    # 现有 wiki（target slug → wiki_id）
    known = {}
    for slug, cfg in domains.items():
        if cfg.get("wiki_id"):
            known[slug] = cfg["wiki_id"]
    for old, new in rename.items():
        if old in old_map and new in domains:
            known[new] = old_map[old]["wiki_id"]
    state.setdefault("created", {})
    for slug, wid in state["created"].items():
        known.setdefault(slug, wid)

    # 读现有页
    live: dict[str, list[dict]] = {}
    for old, cfg in old_map.items():
        wid = cfg["wiki_id"]
        pages = list_pages(wid)
        live[old] = pages

    # 计算每页归属
    moves: dict[tuple[str, str], list[dict]] = defaultdict(list)  # (origin,target) → pages
    final_pages: dict[str, list[dict]] = defaultdict(list)
    for old, pages in live.items():
        tgt_default = def_target(old)
        for p in pages:
            t = assign.get(f"{old}|{p['path']}", tgt_default)
            final_pages[t].append(dict(p, _from=old))
            if t != old:
                moves[(old, t)].append(p)

    print("=== 计划 ===")
    for slug, cfg in domains.items():
        print(f"  {slug:18s} {'new' if slug not in known else known[slug]:16s} "
              f"pages={len(final_pages.get(slug, [])):3d} cap={cfg.get('max_pages')} {cfg['name']}")
    print(f"  移动页数 {sum(len(v) for v in moves.values())}，跨 {len(moves)} 个 (源→目标) 对")
    if not a.apply:
        for (o, t), ps in sorted(moves.items(), key=lambda x: (x[0][1], x[0][0])):
            print(f"    {o} → {t}: {len(ps)}")
        return 0

    # 0) 备份
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    shutil.copy(MAP_PATH, os.path.join(BACKUP_DIR, f"domain_map.json.{ts}"))

    # 1) 建新库 + register
    for slug, cfg in domains.items():
        if slug in known:
            continue
        summary = cfg["summary"].strip()
        assert len(summary) <= MAX_SUMMARY, f"{slug} summary {len(summary)} > {MAX_SUMMARY}"
        detail = kb.call("/wiki/create", {"team_id": TEAM, "name": cfg["name"], "user_id": USER}, auth=True)
        wid = detail["wiki_id"]
        print(f"新建 {slug} → {wid}")
        state["created"][slug] = wid
        save_state(state)
        known[slug] = wid
        register_wiki(wid, cfg["name"], summary, cfg.get("bind") or [])

    # 2) 搬页：先写目标并回读，再删源
    for (origin, target), pages in sorted(moves.items(), key=lambda x: (x[0][1], x[0][0])):
        owid = old_map[origin]["wiki_id"] if origin in old_map else known[origin]
        twid = known[target]
        if owid == twid:  # rename 同库：不动页
            continue
        todo = [p for p in pages if f"{origin}|{p['path']}" not in moved]
        if not todo:
            continue
        print(f"搬页 {origin} → {target}: {len(todo)} 页")
        contents = read_pages(owid, [p["path"] for p in todo])
        pairs = [(p["path"], contents[p["path"]]) for p in todo if p["path"] in contents]
        missing = [p["path"] for p in todo if p["path"] not in contents]
        if missing:
            print(f"  ! 读不到内容，跳过：{missing[:5]}")
        write_pages(twid, pairs)
        # 回读校验
        back = read_pages(twid, [r for r, _ in pairs])
        bad = [r for r, _ in pairs if r not in back]
        if bad:
            raise SystemExit(f"写入校验失败 {target}: {bad[:5]}")
        rm_pages(owid, [r for r, _ in pairs])
        for r, _ in pairs:
            moved.add(f"{origin}|{r}")
        state["moved"] = sorted(moved)
        save_state(state)
        print(f"  完成 {len(pairs)} 页")

    # 3) 新库：0 源 ingest → ready → 结构文件 + meta
    for slug, cfg in domains.items():
        if slug not in state["created"]:
            continue
        wid = known[slug]
        st = wiki_get(wid)
        if st.get("status") != "ready":
            kb.call("/wiki/ingest", {"wiki_id": wid, "team_id": TEAM, "on_busy": "replace"}, auth=True)
            st = wait_ready(wid)
            print(f"  {slug} → {st.get('status')} pages={st.get('page_count')} err={st.get('sync_error')}")
        # onBuildComplete 的自动 summary + TMC callback 是异步的，等它落完再写策划好的 summary
        time.sleep(20)
        parent = cfg.get("template_from") or rename.get(
            next((o for o, n in rename.items() if n == slug), slug), slug)
        for f in ("purpose.md", "schema.md"):
            if not docker_read(wid, f"wiki/{f}"):
                src = docker_read(known.get(parent, wid), f"wiki/{f}")
                if src:
                    docker_write(wid, f"wiki/{f}", src)
        if cfg.get("overview"):
            docker_write(wid, "wiki/overview.md",
                         "---\ntype: overview\ntitle: Overview\ndescription: A global overview of this wiki\n---\n\n"
                         + cfg["overview"].strip() + "\n")
        if cfg.get("log"):
            docker_write(wid, "wiki/log.md", cfg["log"])
        update_meta(wid, cfg["name"], cfg["summary"])
        # index.md 用最终页表重写（ingest 之后可能还缺，统一重写一次）
        docker_write(wid, "wiki/index.md", render_index(list_pages(wid)))

    # 4) 老库：改名/改 summary/overview + 重写 index.md
    for slug, cfg in domains.items():
        if slug not in known or slug in state["created"]:
            continue
        wid = known[slug]
        update_meta(wid, cfg["name"], cfg["summary"])
        if cfg.get("overview"):
            docker_write(wid, "wiki/overview.md",
                         "---\ntype: overview\ntitle: Overview\ndescription: A global overview of this wiki\n---\n\n"
                         + cfg["overview"].strip() + "\n")
        docker_write(wid, "wiki/index.md", render_index(list_pages(wid)))

    # 5) domain_map 落盘
    new_map = {}
    for slug, cfg in domains.items():
        new_map[slug] = {
            "wiki_id": known[slug],
            "name": cfg["name"],
            "summary": cfg["summary"].strip(),
            "bind": cfg.get("bind") or [],
            "max_pages": cfg.get("max_pages"),
            "aliases": cfg.get("aliases") or [slug],
        }
    tmp = MAP_PATH + ".tmp"
    json.dump(new_map, open(tmp, "w"), ensure_ascii=False, indent=2)
    os.replace(tmp, MAP_PATH)
    print(f"domain_map.json 已更新（{len(new_map)} 域），备份在 {BACKUP_DIR}")

    # 6) 验证
    STRUCT = {"index.md", "schema.md", "purpose.md", "log.md", "overview.md"}
    bad = []

    def is_struct(p):
        rel = p["path"][5:] if p["path"].startswith("wiki/") else p["path"]
        return rel in STRUCT

    for slug, cfg in domains.items():
        wid = known[slug]
        info = wiki_get(wid)
        pages = list_pages(wid)
        n = len(pages)
        want = len(final_pages.get(slug, []))
        is_new = slug in state["created"]
        content_n = sum(1 for p in pages if not is_struct(p))
        if info.get("status") != "ready" or (content_n if is_new else n) != want:
            bad.append(f"{slug}: status={info.get('status')} pages={n} content={content_n} want={want}")
        if is_new:
            missing = [f for f in ("index.md", "overview.md", "purpose.md", "schema.md")
                       if not any(p["path"].endswith("/" + f) for p in pages)]
            if missing:
                bad.append(f"{slug}: 缺结构文件 {missing}")
        print(f"  ✓ {slug:18s} {wid} pages={n} status={info.get('status')}")
    if bad:
        print("验证失败：", *bad, sep="\n  ")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
