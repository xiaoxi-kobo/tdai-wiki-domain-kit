#!/usr/bin/env python3
"""wiki_merge.py — 安全、可重入的 N→1 域合并收口工具（补齐 wiki_split.py 缺失的合域能力）。

为什么合域容易踩坑，本脚本逐项做了防线：
  1. 同名/近义页冲突：不粗暴覆盖，自动合并正文不重复段落 + 合并 frontmatter aliases & sources；
  2. 不同标题但同名路径冲突：按 `<topic>-<stem>.md` 自动消歧，绝不覆盖页面；
  3. 逻辑分组保留：为每页 frontmatter 写入 `topic: <映射子专题>`，随后用 wiki_views.py 渲染分组 index.md；
  4. TDAI page/write 的 `locked` 副作用：支持 `--unlock-migrated` 可选清理迁移页的 locked 标记，
     防止页面合并后被冻死无法被后续新对话 ingest 更新；
  5. agent-fixed-asset 截断风险：严格复用 kb._list_bindings() 全量翻页；先绑目标域并校验，再解绑旧域；
  6. 零破坏原则：合域前完整备份 domain_map 与全部 agent 绑定快照；旧源库只从 domain_map 和绑定中退役，
     保留为只读冷备（不删除物理库），支持随时回滚。

计划文件格式见 docs/merge-plan.example.json。

用法：
  ./wiki_merge.py --plan merge_plan.json --dry-run
  ./wiki_merge.py --plan merge_plan.json --apply [--unlock-migrated] [--copy-raw-archive]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PIPE_DIR = Path(__file__).resolve().parent
MCP_DIR = Path(os.environ.get("TDAI_MCP_DIR") or (PIPE_DIR.parent / "mcp"))
for p in (str(PIPE_DIR), str(MCP_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import kb  # noqa: E402
import wiki_views  # noqa: E402
import wlib  # noqa: E402

MAP_PATH = os.environ.get("TDAI_DOMAIN_MAP") or os.path.expanduser("~/.config/tdai-wiki/domain_map.json")
STATE_PATH = os.environ.get("TDAI_MERGE_STATE") or os.path.expanduser("~/.config/tdai-wiki/merge_state.json")
BACKUP_DIR = os.environ.get("TDAI_BACKUP_DIR") or os.path.expanduser("~/backups/wiki-merge")
CONTAINER = os.environ.get("TDAI_CONTAINER", "tdai-memory-hub")
MAX_SUMMARY = 250
MAX_BATCH = 20
STRUCTURAL = wlib.STRUCT_NAMES


def _team() -> str:
    return os.environ.get("ROUTER_TEAM") or os.environ.get("TDAI_TEAM_ID") or ""


def _user() -> str:
    return os.environ.get("ROUTER_USER") or os.environ.get("TDAI_USER_ID") or ""


def _norm_para(s: str) -> str:
    return wlib.norm_title(s)


def merge_markdown_pages(base_md: str, incoming_md: str, *, incoming_topic: str = "") -> str:
    """将 incoming_md 的非重复正文段落、aliases、sources 合并进 base_md。"""
    base_fm, base_body = wlib.parse_frontmatter(base_md)
    inc_fm, inc_body = wlib.parse_frontmatter(incoming_md)

    # 合并正文（保留 base 原文，把 incoming 中不存在的新段落追加到「合并补充」）
    have = {_norm_para(p) for p in base_body.split("\n\n") if len(_norm_para(p)) > 20}
    additions: list[str] = []
    for para in inc_body.split("\n\n"):
        k = _norm_para(para)
        if len(k) > 20 and k not in have:
            have.add(k)
            additions.append(para.strip())

    new_body = base_body.rstrip()
    if additions:
        new_body = new_body + "\n\n## 合并补充\n\n" + "\n\n".join(additions) + "\n"
    else:
        new_body = new_body + "\n"

    # 合并 aliases / sources / tags / topic
    new_aliases: list[str] = []
    inc_title = str(inc_fm.get("title") or "").strip()
    base_title = str(base_fm.get("title") or "").strip()
    if inc_title and wlib.norm_title(inc_title) != wlib.norm_title(base_title):
        new_aliases.append(inc_title)
    if isinstance(inc_fm.get("aliases"), list):
        new_aliases.extend(str(a) for a in inc_fm["aliases"])
    elif inc_fm.get("aliases"):
        new_aliases.append(str(inc_fm["aliases"]))

    new_sources = list(inc_fm.get("sources") or []) if isinstance(inc_fm.get("sources"), list) else []
    new_tags = list(inc_fm.get("tags") or []) if isinstance(inc_fm.get("tags"), list) else []
    if incoming_topic:
        new_tags.append(incoming_topic)

    updates: dict[str, Any] = {}
    if new_aliases:
        updates["aliases"] = new_aliases
    if new_sources:
        updates["sources"] = new_sources
    if new_tags:
        updates["tags"] = new_tags
    if not base_fm.get("topic") and incoming_topic:
        updates["topic"] = incoming_topic

    rebuilt = wlib.dump_frontmatter(base_fm, new_body)
    return wlib.upsert_frontmatter(rebuilt, updates) if updates else rebuilt


def list_content_pages(wid: str) -> list[dict[str, Any]]:
    items = kb.call("/wiki/page/ls", {"wiki_id": wid}, auth=False).get("items") or []
    return [p for p in items if Path(str(p.get("path") or "")).name not in STRUCTURAL]


def read_pages(wid: str, refs: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for i in range(0, len(refs), MAX_BATCH):
        d = kb.call("/wiki/page/read", {"wiki_id": wid, "refs": refs[i: i + MAX_BATCH]}, auth=False)
        for it in d.get("items") or []:
            if not it.get("not_found"):
                out[it.get("ref") or it.get("path")] = it.get("content") or ""
    return out


def write_pages(wid: str, pairs: list[tuple[str, str]]) -> None:
    team = _team()
    for i in range(0, len(pairs), MAX_BATCH):
        chunk = pairs[i: i + MAX_BATCH]
        kb.call(
            "/wiki/page/write",
            {
                "team_id": team,
                "wiki_id": wid,
                "pages": [{"ref": r, "content": c} for r, c in chunk],
            },
            auth=True,
        )


def plan_single_merge(
    *,
    target_slug: str,
    target_pages: dict[str, str],
    source_pages_by_slug: dict[str, dict[str, str]],
    topic_map: dict[str, str],
) -> dict[str, Any]:
    """纯函数计算合并计划（便于干跑预览与单元测试），不触碰任何外部接口。"""
    # 目标库现状索引
    final_by_path: dict[str, str] = {}
    path_by_norm_title: dict[str, str] = {}
    touched_paths: set[str] = set()
    actions: list[dict[str, Any]] = []

    target_topic = topic_map.get(target_slug, "")
    for path, content in sorted(target_pages.items()):
        fm, _ = wlib.parse_frontmatter(content)
        title = str(fm.get("title") or Path(path).stem).strip()
        updated = content
        if target_topic and not fm.get("topic"):
            updated = wlib.upsert_frontmatter(content, {"topic": target_topic, "tags": [target_topic]})
            touched_paths.add(path)
            actions.append({"op": "tag_target", "source": target_slug, "path": path, "topic": target_topic})
        final_by_path[path] = updated
        nt = wlib.norm_title(title)
        if nt:
            path_by_norm_title[nt] = path

    for src_slug, pages in source_pages_by_slug.items():
        if src_slug == target_slug:
            continue
        topic = topic_map.get(src_slug, src_slug)
        for src_path, content in sorted(pages.items()):
            fm, _ = wlib.parse_frontmatter(content)
            title = str(fm.get("title") or Path(src_path).stem).strip()
            nt = wlib.norm_title(title)

            # 1) 同标题冲突 → 正文与元数据合并进目标页（不丢失任何信息）
            if nt and nt in path_by_norm_title:
                dst_path = path_by_norm_title[nt]
                merged = merge_markdown_pages(final_by_path[dst_path], content, incoming_topic=topic)
                final_by_path[dst_path] = merged
                touched_paths.add(dst_path)
                actions.append(
                    {
                        "op": "merge_collision",
                        "source": src_slug,
                        "src_path": src_path,
                        "dst_path": dst_path,
                        "title": title,
                        "topic": topic,
                    }
                )
                continue

            # 2) 不同标题但路径碰撞 → 按 topic 前缀消歧
            dst_path = src_path
            if dst_path in final_by_path:
                p = Path(src_path)
                prefix = wlib.slugify(topic, max_len=24) or wlib.slugify(src_slug, max_len=24) or "merged"
                cand = str(p.with_name(f"{prefix}-{p.name}"))
                n = 2
                while cand in final_by_path:
                    cand = str(p.with_name(f"{prefix}-{n}-{p.name}"))
                    n += 1
                dst_path = cand

            tagged = wlib.upsert_frontmatter(content, {"topic": topic, "tags": [topic]})
            final_by_path[dst_path] = tagged
            touched_paths.add(dst_path)
            if nt:
                path_by_norm_title[nt] = dst_path
            actions.append(
                {
                    "op": "copy_disambiguated" if dst_path != src_path else "copy",
                    "source": src_slug,
                    "src_path": src_path,
                    "dst_path": dst_path,
                    "title": title,
                    "topic": topic,
                }
            )

    writes = [(p, final_by_path[p]) for p in sorted(touched_paths)]
    return {
        "target": target_slug,
        "writes": writes,
        "final_count": len(final_by_path),
        "actions": actions,
        "stats": {
            "total_writes": len(writes),
            "collisions_merged": sum(1 for a in actions if a["op"] == "merge_collision"),
            "disambiguated": sum(1 for a in actions if a["op"] == "copy_disambiguated"),
            "copied": sum(1 for a in actions if a["op"] == "copy"),
            "tagged_target": sum(1 for a in actions if a["op"] == "tag_target"),
        },
    }


def reconcile_agent_bindings(
    agents: list[str],
    *,
    ensure_bound_by_agent: dict[str, set[str]],
    retire_wids: set[str],
    user_id: str,
) -> dict[str, dict[str, Any]]:
    """安全更新所有 agent 的 llm_wiki 绑定（按每个 agent 独立授权集合处理，避免私密/业务域串权）：
    1) 全量翻页读取当前绑定（防 20 条截断）
    2) 先确保该 agent 对应的目标大域全部在绑定列表中并校验
    3) 仅在目标绑定确认生效后，再移除退役旧库 wiki_id
    """
    report: dict[str, dict[str, Any]] = {}
    for ag in agents:
        ensure_bound = sorted(ensure_bound_by_agent.get(ag) or set())
        cur = kb._list_bindings(ag)
        before_ids = [i.get("asset_id") for i in cur if i.get("asset_id")]
        by_id = {
            i["asset_id"]: {
                "asset_id": i["asset_id"],
                "asset_type": i.get("asset_type") or "llm_wiki",
                "created_by": i.get("created_by") or user_id,
            }
            for i in cur
            if i.get("asset_id")
        }
        added = []
        for wid in ensure_bound:
            if wid not in by_id:
                by_id[wid] = {"asset_id": wid, "asset_type": "llm_wiki", "created_by": user_id}
                added.append(wid)
        if added:
            kb.meta_call("/v3/meta/agent-fixed-asset/set", {"agent_id": ag, "bindings": list(by_id.values())})
            after_add = {i.get("asset_id") for i in kb._list_bindings(ag)}
            missing = [w for w in ensure_bound if w not in after_add]
            if missing:
                raise RuntimeError(f"agent {ag} 绑定目标域未生效，中止解绑旧域：{missing}")

        # 仅剔除 retire_wids（绝不剔除当前 agent 仍需保留的 ensure_bound 目标）
        safe_retire = set(retire_wids) - set(ensure_bound)
        removed = [w for w in list(by_id.keys()) if w in safe_retire]
        if removed:
            kept = [v for k, v in by_id.items() if k not in safe_retire]
            kb.meta_call("/v3/meta/agent-fixed-asset/set", {"agent_id": ag, "bindings": kept})
            after_rm = kb._list_bindings(ag)
            expected = len(by_id) - len(removed)
            if len(after_rm) != expected:
                raise RuntimeError(f"agent {ag} 解绑校验异常：期望 {expected} 条，实得 {len(after_rm)} 条")
            still = safe_retire & {i.get("asset_id") for i in after_rm}
            if still:
                raise RuntimeError(f"agent {ag} 旧库未解绑干净：{sorted(still)}")
            final_count = len(after_rm)
        else:
            final_count = len(by_id)

        report[ag] = {
            "before": len(before_ids),
            "added": added,
            "removed": removed,
            "after": final_count,
        }
    return report


def update_target_meta(wid: str, name: str, summary: str) -> None:
    s = summary.strip()
    if len(s) > MAX_SUMMARY:
        raise ValueError(f"{wid} summary length {len(s)} > {MAX_SUMMARY}")
    kb.call("/wiki/update-meta", {"wiki_id": wid, "name": name, "summary": s}, auth=True)
    kb.meta_call("/v3/knowledge/update", {"knowledge_id": wid, "name": name, "summary": s})
    try:
        kb.meta_call("/v3/meta/asset/update", {"asset_id": wid, "name": name, "description": s})
    except SystemExit as e:
        print(f"  [warn] asset update {wid}: {e}", file=sys.stderr)


def copy_raw_archive(src_wid: str, dst_wid: str, src_slug: str) -> None:
    """将源库 raw/sources 归档拷贝至目标库 raw/migrated-<src_slug>/ 留痕，不触发重复编译。"""
    team = _team()
    if not team:
        return
    src_dir = f"/data/knowledge/default/{team}/{src_wid}/raw/sources"
    dst_dir = f"/data/knowledge/default/{team}/{dst_wid}/raw/migrated-{wlib.slugify(src_slug, 40)}"
    cmd = f"if [ -d '{src_dir}' ]; then mkdir -p '{dst_dir}' && cp -a '{src_dir}/.' '{dst_dir}/'; fi"
    subprocess.run(["sudo", "-n", "docker", "exec", CONTAINER, "sh", "-c", cmd], check=True)


def unlock_migrated_pages(wid: str, refs: list[str]) -> int:
    """移除 TDAI /wiki/page/write 注入的 `locked: true` 标记（仅针对本次迁移页），防止后续 ingest 冻死。"""
    team = _team()
    if not team or not refs:
        return 0
    script = (
        "import pathlib, re, sys\n"
        "root = pathlib.Path(sys.argv[1])\n"
        "n = 0\n"
        "for ref in sys.argv[2:]:\n"
        "    p = root / ref\n"
        "    if not p.is_file(): continue\n"
        "    txt = p.read_text(encoding='utf-8', errors='replace')\n"
        "    new = re.sub(r'(?m)^locked:\\s*true\\s*\\n', '', txt)\n"
        "    if new != txt:\n"
        "        p.write_text(new, encoding='utf-8')\n"
        "        n += 1\n"
        "print(n)\n"
    )
    wiki_root = f"/data/knowledge/default/{team}/{wid}"
    res = subprocess.run(
        ["sudo", "-n", "docker", "exec", CONTAINER, "python3", "-c", script, wiki_root, *refs],
        capture_output=True,
        text=True,
        check=True,
    )
    return int((res.stdout or "0").strip() or 0)


def restart_hub_and_wait(sample_wids: list[str], timeout: int = 120) -> bool:
    """重启 tdai-memory-hub 刷新磁盘索引与读连接缓存（不动 memory-core / proxy）。"""
    subprocess.run(["sudo", "-n", "docker", "restart", CONTAINER], check=True, timeout=180)
    deadline = time.time() + timeout
    probe = sample_wids[0] if sample_wids else ""
    while time.time() < deadline:
        try:
            if probe:
                d = kb.call("/wiki/get", {"wiki_id": probe}, auth=False, timeout=10)
                if d.get("wiki_id"):
                    return True
            else:
                return True
        except Exception:
            time.sleep(2)
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Safe N->1 TDAI domain merge tool")
    ap.add_argument("--plan", required=True, help="merge plan JSON path")
    ap.add_argument("--dry-run", action="store_true", help="只预览合域计划与碰撞明细，不写入")
    ap.add_argument("--apply", action="store_true", help="真正执行合域")
    ap.add_argument("--unlock-migrated", action="store_true", help="移除迁移页上的 locked: true 标记")
    ap.add_argument("--copy-raw-archive", action="store_true", help="将旧库 raw/sources 归档拷贝进目标库 raw/migrated-*")
    ap.add_argument("--restart-hub", action="store_true", help="合域写盘后重启 hub 刷新索引与 page_count")
    ap.add_argument("--domain-map", default=MAP_PATH)
    a = ap.parse_args()

    plan = json.loads(Path(a.plan).read_text(encoding="utf-8"))
    old_map: dict[str, dict[str, Any]] = json.loads(Path(a.domain_map).read_text(encoding="utf-8"))
    merges = plan.get("merges") or []
    if not merges:
        raise SystemExit("plan.merges 为空")

    # 预检所有域与 summary 长度
    for spec in merges:
        tgt = spec["target"]
        if tgt not in old_map:
            raise SystemExit(f"目标域不在 domain_map 中：{tgt}")
        for s in spec.get("sources") or []:
            if s not in old_map:
                raise SystemExit(f"源域不在 domain_map 中：{s}")
        summ = (spec.get("target_summary") or old_map[tgt].get("summary") or "").strip()
        if len(summ) > MAX_SUMMARY:
            raise SystemExit(f"目标域 {tgt} summary 长度 {len(summ)} > {MAX_SUMMARY}")

    # 拉取全量内容并生成合并计划
    computed: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for spec in merges:
        tgt = spec["target"]
        t_wid = old_map[tgt]["wiki_id"]
        t_refs = [p["path"] for p in list_content_pages(t_wid)]
        t_pages = read_pages(t_wid, t_refs)

        src_pages: dict[str, dict[str, str]] = {}
        for s in spec.get("sources") or []:
            if s == tgt:
                continue
            s_wid = old_map[s]["wiki_id"]
            s_refs = [p["path"] for p in list_content_pages(s_wid)]
            src_pages[s] = read_pages(s_wid, s_refs)

        res = plan_single_merge(
            target_slug=tgt,
            target_pages=t_pages,
            source_pages_by_slug=src_pages,
            topic_map=spec.get("topic_map") or {},
        )
        computed.append((spec, res))
        out_slug = (spec.get("new_slug") or tgt).strip()
        slug_label = f"{tgt} -> {out_slug}" if out_slug != tgt else tgt
        print(
            f"[MERGE PLAN] {slug_label} <= {spec.get('sources')}: "
            f"final_pages={res['final_count']} writes={res['stats']['total_writes']} "
            f"collisions_merged={res['stats']['collisions_merged']} "
            f"disambiguated={res['stats']['disambiguated']}"
        )

    if not a.apply or a.dry_run:
        print("（dry-run：未写入任何数据）")
        return 0

    # 1) 备份 domain_map 与所有 agent 当前绑定
    ts = time.strftime("%Y%m%d-%H%M%S")
    bkp_dir = Path(BACKUP_DIR) / f"merge-{ts}"
    bkp_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(a.domain_map, bkp_dir / "domain_map.json.bak")

    agents = list(plan.get("agents") or [])
    if not agents:
        agents = sorted({ag for cfg in old_map.values() for ag in (cfg.get("bind") or [])})
    bindings_snap = {ag: kb._list_bindings(ag) for ag in agents}
    (bkp_dir / "agent_bindings.bak.json").write_text(
        json.dumps(bindings_snap, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"已备份 domain_map 与 agent 绑定快照至 {bkp_dir}")

    # 2) 逐组执行写页 → 回读校验 → 可选 raw 归档/去锁 → 更新元信息与分组 index.md
    new_map = json.loads(json.dumps(old_map))
    ensure_bound_by_agent: dict[str, set[str]] = {ag: set() for ag in agents}
    retire_wids: set[str] = set()
    touched_wids: list[str] = []

    for spec, res in computed:
        tgt = spec["target"]
        out_slug = (spec.get("new_slug") or tgt).strip()
        t_wid = old_map[tgt]["wiki_id"]
        touched_wids.append(t_wid)
        writes = res["writes"]
        if writes:
            write_pages(t_wid, writes)
            back = read_pages(t_wid, [r for r, _ in writes])
            missing = [r for r, _ in writes if r not in back]
            if missing:
                raise SystemExit(f"合域回读校验失败 {tgt}: 缺 {missing[:5]}（已中止，未改动绑定与 domain_map）")
            print(f"  ✓ {out_slug}: 写入并回读校验通过 {len(writes)} 页")

        if a.unlock_migrated and writes:
            n_u = unlock_migrated_pages(t_wid, [r for r, _ in writes])
            print(f"  ✓ {out_slug}: 解除 locked 标记 {n_u} 页")

        if a.copy_raw_archive:
            for s in spec.get("sources") or []:
                if s != tgt:
                    copy_raw_archive(old_map[s]["wiki_id"], t_wid, s)

        # 合并元信息与 aliases / bind（支持显式 target_bind 或自动取参与域并集）
        merged_name = (spec.get("target_name") or old_map[tgt].get("name") or out_slug).strip()
        merged_summary = (spec.get("target_summary") or old_map[tgt].get("summary") or "").strip()
        merged_aliases = list(spec.get("target_aliases") or [])
        if not merged_aliases:
            seen_a: set[str] = set()
            for slug in [tgt] + list(spec.get("sources") or []):
                for al in old_map.get(slug, {}).get("aliases") or []:
                    if al not in seen_a:
                        merged_aliases.append(al)
                        seen_a.add(al)
        if spec.get("target_bind") is not None:
            merged_binds = sorted(str(ag) for ag in spec["target_bind"] if str(ag).strip())
        else:
            merged_binds = sorted(
                {
                    ag
                    for slug in [tgt] + list(spec.get("sources") or [])
                    for ag in (old_map.get(slug, {}).get("bind") or [])
                }
            )
        new_cap = int(
            spec.get("target_max_pages")
            or max(int(old_map[tgt].get("max_pages") or 60), res["final_count"] + 60)
        )

        update_target_meta(t_wid, merged_name, merged_summary)
        entry = dict(old_map[tgt])
        entry.update(
            name=merged_name,
            summary=merged_summary,
            aliases=merged_aliases,
            bind=merged_binds,
            max_pages=new_cap,
            topics=sorted(set((spec.get("topic_map") or {}).values())),
        )
        if spec.get("topic_labels"):
            entry["topic_labels"] = spec["topic_labels"]

        if out_slug != tgt:
            new_map.pop(tgt, None)
        new_map[out_slug] = entry

        for ag in merged_binds:
            ensure_bound_by_agent.setdefault(ag, set()).add(t_wid)

        if spec.get("retire_sources", True):
            for s in spec.get("sources") or []:
                if s != tgt:
                    retire_wids.add(old_map[s]["wiki_id"])
                    new_map.pop(s, None)

        # 渲染二级分组 index.md
        try:
            wiki_views.write_index_file(
                t_wid,
                wiki_views.render_grouped_index(
                    wiki_views.fetch_enriched_pages(t_wid),
                    domain_name=merged_name,
                    topic_labels=spec.get("topic_labels"),
                ),
            )
            print(f"  ✓ {out_slug}: 已更新按 topic 分组的 index.md")
        except Exception as e:
            print(f"  [warn] {out_slug} 更新 index.md 失败（可稍后用 wiki_views.py 补跑）：{e}", file=sys.stderr)

    # 3) 安全更新所有 Agent 绑定（按每个 agent 各自授权集合先绑目标，再摘除退役源库）
    if agents and (any(ensure_bound_by_agent.values()) or retire_wids):
        bind_rep = reconcile_agent_bindings(
            agents,
            ensure_bound_by_agent=ensure_bound_by_agent,
            retire_wids=retire_wids,
            user_id=_user(),
        )
        print("Agent 绑定更新：", json.dumps(bind_rep, ensure_ascii=False))

    # 4) 原子写回 domain_map.json
    tmp = Path(a.domain_map).with_suffix(".tmp")
    tmp.write_text(json.dumps(new_map, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, a.domain_map)
    print(f"domain_map 已更新：{len(old_map)} 域 → {len(new_map)} 域（备份在 {bkp_dir}）")

    # 4.5) 可选重启 hub 刷新磁盘改动（去 locked + 分组 index.md + page_count）
    if a.restart_hub:
        ok_hub = restart_hub_and_wait(touched_wids)
        print(f"hub 重启同步完成：ok={ok_hub}")

    # 5) 尝试刷新侧车语义索引
    try:
        import semantic_index  # noqa: E402

        st = semantic_index.rebuild()
        print("侧车索引已重建：", json.dumps(st, ensure_ascii=False))
    except Exception as e:
        print(f"[warn] 侧车索引重建跳过：{e}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
