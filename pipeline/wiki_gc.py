#!/usr/bin/env python3
"""wiki_gc.py — 域 wiki 的重复页治理（存量）+ 体检（给 cron 用）。

为什么需要：KS 的 ingest 每次生成页时，slug 由「本次 title」现算，
同一个概念换个叫法就是新页。memory-hub:dedupe 补丁已经能拦住「标题字符串相近」的
新增，但补丁管不了两件事：① 补丁上线前已经堆出来的存量重复页；② 标题差异太大
（"AI 交易代理执行模式" vs "AI 代客操盘授权模式"）—— 后者只能靠词表，脚本会报出来。

做法：
  1. 遍历 domain_map 里所有库，status 不是 ready 的报出来
  2. page/ls 拉页面，按 (type, 归一化 title) 分组
  3. 组内 >1 页 → 保留正文最长的一页做 canonical，把其余页里 canonical 没有的段落并进去，
     然后 /wiki/page/rm 删掉其余页（KS API，带级联索引维护，别手动 rm 文件）
  4. 页数超 max_pages 的报表
  5. 归一化后仍不同、但编辑距离 ≤4 的「疑似同义」对，只报告不动手（要人/模型拍板）

用法：
  ./wiki_gc.py --dry-run       只看计划（默认）
  ./wiki_gc.py --apply         执行合并删除
  ./wiki_gc.py --quiet         只打印问题摘要，没问题时无输出（cron 用）
退出码：0 正常；1 发现无法自动处理的问题
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

PIPE_DIR = Path(__file__).resolve().parent
MCP_DIR = Path(os.environ.get("TDAI_MCP_DIR") or (PIPE_DIR.parent / "mcp"))
for p in (str(PIPE_DIR), str(MCP_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)
import kb  # noqa: E402
import wlib  # noqa: E402

MAP_PATH = os.environ.get("TDAI_DOMAIN_MAP") or os.path.expanduser("~/.config/tdai-wiki/domain_map.json")
STATE_PATH = os.path.expanduser("~/.config/tdai-wiki/gc_state.json")
MAX_BATCH = 20  # KS API 单次上限


def norm(t: str) -> str:
    return re.sub(r"[\s\-—_·・.,，。:：;；、!！?？'\"“”‘’()（）\[\]【】/\\|]", "", (t or "")).lower()


def edit_dist(a: str, b: str) -> int:
    if a == b:
        return 0
    if abs(len(a) - len(b)) > 4:
        return 99
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (0 if ca == cb else 1)))
        prev = cur
    return prev[-1]


def get_pages(wid: str) -> list[dict]:
    d = kb.call("/wiki/page/ls", {"wiki_id": wid}, auth=False)
    return d.get("items") or []


def read_page(wid: str, ref: str) -> str:
    try:
        d = kb.call("/wiki/page/read", {"wiki_id": wid, "refs": [ref]}, auth=False)
        items = d.get("items") or []
        if items:
            return items[0].get("content") or ""
    except SystemExit:
        pass
    return ""


def rm_pages(wid: str, refs: list[str], team: str) -> None:
    for i in range(0, len(refs), MAX_BATCH):
        chunk = refs[i:i + MAX_BATCH]
        kb.call("/wiki/page/rm", {"team_id": team, "wiki_id": wid, "refs": chunk}, auth=True)


def write_page(wid: str, ref: str, content: str, team: str) -> None:
    kb.call("/wiki/page/write",
            {"team_id": team, "wiki_id": wid, "pages": [{"ref": ref, "content": content}]},
            auth=True)


def merge_bodies(bodies: list[str], extra_aliases: list[str] | None = None) -> str:
    """保留第一页（canonical 原文），把后面各页中 canonical 没有的整段并进去，并把被合并标题写入 frontmatter aliases。"""
    base = bodies[0]
    have = {norm(p) for p in base.split("\n\n") if len(norm(p)) > 20}
    add: list[str] = []
    aliases: list[str] = list(extra_aliases or [])
    extra_sources: list[str] = []
    for b in bodies[1:]:
        fm_b, body_b = wlib.parse_frontmatter(b)
        if fm_b.get("title"):
            aliases.append(str(fm_b["title"]))
        if isinstance(fm_b.get("aliases"), list):
            aliases.extend(str(x) for x in fm_b["aliases"])
        if isinstance(fm_b.get("sources"), list):
            extra_sources.extend(str(x) for x in fm_b["sources"])
        for para in body_b.split("\n\n"):
            k = norm(para)
            if len(k) > 20 and k not in have:
                have.add(k)
                add.append(para.strip())
    merged = base
    if add:
        merged = base.rstrip() + "\n\n## 合并补充\n\n" + "\n\n".join(add) + "\n"
    base_fm, _ = wlib.parse_frontmatter(merged)
    base_title_norm = norm(str(base_fm.get("title") or ""))
    clean_aliases = [a.strip() for a in aliases if a and norm(a) != base_title_norm]
    updates: dict = {}
    if clean_aliases:
        updates["aliases"] = clean_aliases
    if extra_sources:
        updates["sources"] = extra_sources
    if updates:
        merged = wlib.upsert_frontmatter(merged, updates)
    return merged


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--aggressive", action="store_true",
                    help="近似同义页也合并（内容不丢，会写进「合并补充」段，并自动把旧标题写进 aliases）")
    ap.add_argument("--semantic", action="store_true",
                    help="附加全库语义侧车查重报告（含跨域重复与同义改写候选，只报不删）")
    ap.add_argument("--semantic-threshold", type=float, default=0.84)
    ap.add_argument("--team", default=os.environ.get("TEAM_ID") or os.environ.get("TDAI_TEAM_ID") or "")
    a = ap.parse_args()
    dos = json.load(open(MAP_PATH, encoding="utf-8"))
    problems: list[str] = []
    actions: list[str] = []
    stats = {"libs": 0, "pages": 0, "groups": 0, "merged": 0, "deleted": 0, "suspects": 0}

    for slug, cfg in dos.items():
        if slug == "personal":
            continue  # personal 禁区：批量治理（同名合并/归档/主题化）一律不触碰个人库
        wid = cfg.get("wiki_id")
        if not wid:
            continue
        stats["libs"] += 1
        try:
            info = kb.call("/wiki/get", {"wiki_id": wid}, auth=False)
        except SystemExit as e:
            problems.append(f"{slug}({wid}): 取不到元信息 {e}")
            continue
        st = info.get("status") or ""
        if st != "ready":
            problems.append(f"{slug}「{info.get('name') or slug}」status={st}（需重跑 ingest）")
            continue
        pages = get_pages(wid)
        stats["pages"] += len(pages)
        if not pages:
            problems.append(f"{slug}: 0 页")
            continue
        cap = int(cfg.get("max_pages") or 15)
        if len(pages) > cap:
            problems.append(f"{slug}: {len(pages)} 页 > max_pages {cap}")

        deleted_paths: set[str] = set()
        groups: dict[str, list[dict]] = {}
        for p in pages:
            title = (p.get("title") or "").strip()
            if not title:
                continue
            groups.setdefault(norm(title), []).append(p)

        for key, grp in groups.items():
            if len(grp) <= 1:
                continue
            types = {((x.get("type") or "").strip()) for x in grp} - {"other", ""}
            if len(types) > 1:
                problems.append(f"{slug}: 「{grp[0].get('title')}」同名但类型不同 {sorted(types)}（需人工判断）")
                continue
            stats["groups"] += 1
            grp.sort(key=lambda x: -(len(x.get("description") or "") + len(x.get("title") or "")))
            target = grp[0]
            losers = grp[1:]
            actions.append(f"{slug}: 「{target.get('title')}」保留 {target.get('path')}，合并删除 "
                           + ", ".join(f"{(x.get('title'))}({x.get('path')})" for x in losers))
            if a.apply:
                bodies = [read_page(wid, target["path"])] + [read_page(wid, x["path"]) for x in losers]
                dropped_titles = [str(x.get("title") or "") for x in losers if x.get("title")]
                merged = merge_bodies([b for b in bodies if b], extra_aliases=dropped_titles)
                if merged:
                    write_page(wid, target["path"], merged, a.team)
                rm_pages(wid, [x["path"] for x in losers], a.team)
                deleted_paths.update(x["path"] for x in losers)
                stats["merged"] += 1
                stats["deleted"] += len(losers)

        # B 类：source 页的「事实增量」按月份并成一页（确定性规则，不需要模型判断）
        src_month: dict[str, list[dict]] = {}
        for p in pages:
            if p.get("path") in deleted_paths:
                continue
            if (p.get("type") or "").strip() != "source":
                continue
            t = p.get("title") or ""
            if "事实增量" not in t:
                continue
            m = re.search(r"(\d{4})-(\d{2})-\d{2}", t)
            if not m:
                continue
            src_month.setdefault(f"{m.group(1)}-{m.group(2)}", []).append(p)
        for month, grp in src_month.items():
            if len(grp) <= 1:
                continue
            stats["groups"] += 1
            grp.sort(key=lambda x: -(len(x.get("description") or "") + len(x.get("title") or "")))
            target, losers = grp[0], grp[1:]
            actions.append(f"{slug}: sources {month} 归档 —— 保留「{target.get('title')}」，并 "
                           + ", ".join(f"{(x.get('title'))}" for x in losers))
            if a.apply:
                bodies = [read_page(wid, target["path"])] + [read_page(wid, x["path"]) for x in losers]
                dropped_titles = [str(x.get("title") or "") for x in losers if x.get("title")]
                merged = merge_bodies([b for b in bodies if b], extra_aliases=dropped_titles)
                if merged:
                    write_page(wid, target["path"], merged, a.team)
                rm_pages(wid, [x["path"] for x in losers], a.team)
                deleted_paths.update(x["path"] for x in losers)
                stats["merged"] += 1
                stats["deleted"] += len(losers)

        # 疑似同义（归一化不同但很像）：只报。阈值按标题长度收紧，短标题一律只认差 1 个字，
        # 否则「abc」≈「abd」这种 3~4 字串会互相误配出一堆噪音。
        def tol(n: int) -> int:
            if n <= 4:
                return 1
            if n <= 8:
                return 2
            return 3

        titles = [(t, ps[0]) for t, ps in groups.items()]
        for i in range(len(titles)):
            for j in range(i + 1, len(titles)):
                a1, p1 = titles[i]
                a2, p2 = titles[j]
                if not a1 or not a2 or p1.get("type") != p2.get("type"):
                    continue
                if abs(len(a1) - len(a2)) > 3:
                    continue
                if edit_dist(a1, a2) > tol(min(len(a1), len(a2))):
                    continue
                stats["suspects"] += 1
                pa, pb = p1.get("path"), p2.get("path")
                # 实体名差一个字往往是不同实体（人名 A≠人名 B、机构 A≠机构 B），
                # 所以 entity 只认「短名是长名前缀且差 1 字」；concept 才允许编辑距离。
                typ_a = (p1.get("type") or "").strip()
                is_prefix = (min(len(a1), len(a2)) >= 2
                             and abs(len(a1) - len(a2)) == 1
                             and (a1.startswith(a2) or a2.startswith(a1)))
                safe = (typ_a != "entity") or is_prefix
                if not safe:
                    if stats["suspects"] <= 30:
                        actions.append(f"{slug}: 实体近似但不敢合（需人工）「{p1.get('title')}」≈「{p2.get('title')}」")
                    continue
                if not a.aggressive or pa in deleted_paths or pb in deleted_paths:
                    if stats["suspects"] <= 30:
                        actions.append(f"{slug}: 疑似同义（未动）「{p1.get('title')}」≈「{p2.get('title')}」")
                    continue
                # 保留描述更长的那页做规范页，另一页内容并入后删除
                keep, drop = (p1, p2) if len(p1.get("description") or "") >= len(p2.get("description") or "") else (p2, p1)
                actions.append(f"{slug}: 近似合并「{drop.get('title')}」→「{keep.get('title')}」({keep.get('path')})")
                if a.apply:
                    bodies = [read_page(wid, keep["path"]), read_page(wid, drop["path"])]
                    merged = merge_bodies([b for b in bodies if b], extra_aliases=[str(drop.get("title") or "")])
                    if merged:
                        write_page(wid, keep["path"], merged, a.team)
                    rm_pages(wid, [drop["path"]], a.team)
                    deleted_paths.update({keep["path"], drop["path"]})  # 两边都锁住，避免连环合并
                    stats["merged"] += 1
                    stats["deleted"] += 1

    if a.semantic:
        try:
            import semantic_index  # noqa: E402

            pairs = semantic_index.find_duplicate_pairs(min_similarity=a.semantic_threshold, include_cross_domain=True)
            stats["semantic_pairs"] = len(pairs)
            for pair in pairs[:25]:
                tag = "跨域" if pair["cross_domain"] else "同域"
                actions.append(
                    f"[semantic/{tag} {pair['reason']}={pair['similarity']}] "
                    f"[{pair['a']['domain']}]「{pair['a']['title']}」≈ [{pair['b']['domain']}]「{pair['b']['title']}」"
                )
        except Exception as exc:
            problems.append(f"semantic_index 查重跳过：{exc}")

    mode = "APPLY" if a.apply else "DRY-RUN"
    summary = (f"[{mode}] 库 {stats['libs']} 个 / 页 {stats['pages']} / 重复组 {stats['groups']} / "
               f"{'已合并 ' + str(stats['merged']) + ' 组、删 ' + str(stats['deleted']) + ' 页' if a.apply else '可合并 ' + str(stats['groups']) + ' 组'} / "
               f"疑似同义 {stats['suspects']} 对")

    if not a.quiet:
        print(summary)
        for x in actions:
            print("  -", x)
        if problems:
            print("问题：")
            for p in problems:
                print("  !", p)
    else:
        if problems or (a.apply and stats["deleted"]):
            print(summary)
            for p in problems:
                print("  !", p)

    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    json.dump({**stats, "problems": problems, "ts": int(time.time())},
              open(STATE_PATH, "w"), ensure_ascii=False, indent=1)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
