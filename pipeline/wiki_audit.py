#!/usr/bin/env python3
"""tdai wiki 数据体检（只读，需要 sudo 读 docker volume）。

用法:
  sudo python3 wiki_audit.py [--json out.json]

口径:
  - 只统计 domain_map.json 里的活跃域（跳过已退役库）
  - 每个 wiki 的 wiki/**/*.md 去掉 5 个结构页（index/log/purpose/schema/overview）
  - 断链 = 按归一化 title 或文件名 slug 在本域匹配不到；同时统计"在别域存在"的数
  - 近似标题 = 归一化后相似度 >= 0.82
  - 近似正文 = 去空白后 5-gram Jaccard >= 0.55（模板页会高分，需人工看）
  - 同时对照 knowledge_wiki.page_count（含 5 个结构页，故应 = 内容页 + 5）
退出码 0 = 成功；本脚本不写入任何 TDAI 数据。
"""
import argparse
import collections
import difflib
import glob
import hashlib
import json
import os
import re
import sqlite3
import sys

STRUCT = {"index.md", "log.md", "purpose.md", "schema.md", "overview.md"}
DEFAULT_ROOT = os.environ.get("TDAI_WIKI_DATA_ROOT") or os.path.join(os.getcwd(), "knowledge-data")
DEFAULT_MAP = os.environ.get("TDAI_DOMAIN_MAP") or os.path.join(os.getcwd(), "domain_map.json")
DEFAULT_DB = os.environ.get("TDAI_KNOWLEDGE_DB") or os.path.join(os.getcwd(), "knowledge.db")


def parse_fm(text):
    fm, body = {}, text
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            raw, body = text[3:end], text[end + 4:]
            key = None
            for line in raw.splitlines():
                if re.match(r"^\s*-\s+", line) and key:
                    if not isinstance(fm.get(key), list):
                        fm[key] = []
                    fm[key].append(line.strip()[2:].strip().strip('"'))
                    continue
                m = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
                if m:
                    key, val = m.group(1), m.group(2).strip()
                    if val == "":
                        fm[key] = []
                    elif val.startswith("["):
                        try:
                            fm[key] = json.loads(val.replace("'", '"'))
                        except Exception:
                            fm[key] = [x.strip().strip('"') for x in val.strip("[]").split(",") if x.strip()]
                    else:
                        fm[key] = val.strip('"')
    return fm, body


def norm(s):
    return re.sub(r"[\s\-_/（）()【】\[\]·、,，.。:：]+", "", (s or "").lower())


def shingles(text, n=5):
    t = re.sub(r"\s+", "", text)
    return {hash(t[i:i + n]) for i in range(max(0, len(t) - n + 1))}


def load_domains(path):
    raw = json.load(open(path, encoding="utf-8"))
    # 兼容 {domain: {wiki_id,...}} 或列表
    if isinstance(raw, dict) and "domains" in raw:
        raw = raw["domains"]
    return {k: (v if isinstance(v, dict) else {"wiki_id": v}) for k, v in raw.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", dest="out", default="")
    ap.add_argument("--wiki-root", default=DEFAULT_ROOT)
    ap.add_argument("--domain-map", default=DEFAULT_MAP)
    ap.add_argument("--db", default=DEFAULT_DB)
    args = ap.parse_args()

    dma = load_domains(args.domain_map)
    issues = collections.defaultdict(list)
    result = {"domains": {}, "issues": {}}
    all_pages = []  # (domain, path, title)

    for dom, meta in dma.items():
        wid = meta["wiki_id"]
        base = os.path.join(args.wiki_root, wid)
        ppaths = [p for p in glob.glob(os.path.join(base, "wiki", "**", "*.md"), recursive=True)
                  if os.path.basename(p) not in STRUCT]
        rpaths = glob.glob(os.path.join(base, "raw", "sources", "*.md"))
        pages = []
        for p in sorted(ppaths):
            txt = open(p, encoding="utf-8", errors="replace").read()
            fm, body = parse_fm(txt)
            pg = {"path": os.path.relpath(p, base), "fm": fm, "body": body, "len": len(body.strip()),
                  "title": fm.get("title", "") or "", "type": fm.get("type", "") or "",
                  "sources": fm.get("sources", [])}
            pg["md5"] = hashlib.md5(re.sub(r"\s+", "", body).encode()).hexdigest()
            pages.append(pg)
        all_pages += [(dom, pg["path"], pg["title"]) for pg in pages]
        d = {"wiki_id": wid, "pages": len(pages), "raws": len(rpaths),
             "types": dict(collections.Counter(pg["type"] or "(none)" for pg in pages)),
             "missing_title": sum(1 for pg in pages if not pg["title"]),
             "missing_type": sum(1 for pg in pages if not pg["type"]),
             "missing_sources": sum(1 for pg in pages if pg["type"] != "source" and not pg["sources"]),
             "stubs_lt200": sum(1 for pg in pages if pg["type"] != "source" and pg["len"] < 200)}
        result["domains"][dom] = d

        for pg in pages:
            if not pg["title"]:
                issues["missing_title"].append((dom, pg["path"]))
            if pg["type"] != "source" and pg["len"] < 200:
                issues["stubs_lt200"].append((dom, pg["path"], pg["len"]))

        bykey = collections.defaultdict(list)
        for pg in pages:
            if pg["title"]:
                bykey[norm(pg["title"])].append(pg["path"])
        for k, v in bykey.items():
            if len(v) > 1:
                issues["dup_title_in_domain"].append((dom, v))

        bymd5 = collections.defaultdict(list)
        for pg in pages:
            if pg["len"] > 100:
                bymd5[pg["md5"]].append(pg["path"])
        for v in bymd5.values():
            if len(v) > 1:
                issues["dup_content"].append((dom, v))

        titles_norm = {norm(pg["title"]) for pg in pages if pg["title"]}
        slugs = {os.path.splitext(os.path.basename(pg["path"]))[0].lower() for pg in pages}
        dangling = collections.Counter()
        for pg in pages:
            for m in re.finditer(r"\[\[([^\]|#]+)", pg["body"]):
                t = norm(m.group(1))
                if t not in titles_norm and t not in slugs:
                    dangling[m.group(1).strip()] += 1
        d["dangling_links"] = sum(dangling.values())
        d["dangling_unique"] = len(dangling)
        for k, v in dangling.most_common(5):
            issues["dangling_top"].append((dom, k, v))

        ts = [(norm(pg["title"]), pg["path"]) for pg in pages if pg["title"]]
        for i in range(len(ts)):
            for j in range(i + 1, len(ts)):
                a, b = ts[i][0], ts[j][0]
                if not a or not b or a == b:
                    continue
                if abs(len(a) - len(b)) <= max(3, 0.3 * max(len(a), len(b))):
                    r = difflib.SequenceMatcher(None, a, b).ratio()
                    if r >= 0.82:
                        issues["near_dup_title"].append((dom, ts[i][1], ts[j][1], round(r, 2)))

        cand = [pg for pg in pages if pg["len"] >= 200]
        sh = {pg["path"]: shingles(pg["body"]) for pg in cand}
        for i in range(len(cand)):
            for j in range(i + 1, len(cand)):
                a, b = cand[i], cand[j]
                if min(a["len"], b["len"]) / max(a["len"], b["len"]) < 0.6:
                    continue
                sa, sb = sh[a["path"]], sh[b["path"]]
                if not sa or not sb:
                    continue
                inter = len(sa & sb)
                union = len(sa) + len(sb) - inter
                if union and inter / union >= 0.55:
                    issues["near_dup_content"].append((dom, a["path"], b["path"], round(inter / union, 2)))

    # 断链分类（本域解决不了：别域存在 vs 真不存在）
    global_titles = {norm(t) for _, _, t in all_pages if t}
    other_domain = missing = 0
    for dom, meta in dma.items():
        wid = meta["wiki_id"]
        base = os.path.join(args.wiki_root, wid)
        ps = [p for p in glob.glob(os.path.join(base, "wiki", "**", "*.md"), recursive=True)
              if os.path.basename(p) not in STRUCT]
        tset = {norm(parse_fm(open(p, errors="replace").read())[0].get("title", "")) for p in ps}
        sset = {os.path.splitext(os.path.basename(p))[0].lower() for p in ps}
        for p in ps:
            txt = open(p, errors="replace").read()
            for m in re.finditer(r"\[\[([^\]|#]+)", txt):
                t = norm(m.group(1))
                if t in tset or t in sset:
                    continue
                if t in global_titles:
                    other_domain += 1
                else:
                    missing += 1
    result["links"] = {"other_domain": other_domain, "missing": missing}

    # 跨域重名
    byt = collections.defaultdict(list)
    for d_, p_, t in all_pages:
        if t:
            byt[norm(t)].append((d_, p_))
    for k, v in byt.items():
        if len({x[0] for x in v}) > 1:
            issues["dup_title_cross_domain"].append(v)

    # DB 一致性（可选）
    if args.db and os.path.exists(args.db):
        try:
            con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
            rows = con.execute("select wiki_id, name, status, page_count from knowledge_wiki").fetchall()
            dbi = {r[0]: r for r in rows}
            mism = []
            for dom, meta in dma.items():
                wid = meta["wiki_id"]
                r = dbi.get(wid)
                files = len(glob.glob(os.path.join(args.wiki_root, wid, "wiki", "**", "*.md"), recursive=True))
                if not r or r[2] != "ready" or r[3] != files:
                    mism.append((dom, wid, r[2] if r else None, r[3] if r else None, files))
            result["db"] = {"wikis": len(dbi), "mismatch": mism}
            con.close()
        except Exception as e:  # noqa: BLE001
            result["db"] = {"error": str(e)}

    result["pages_total"] = sum(d["pages"] for d in result["domains"].values())
    result["issues"] = {k: v for k, v in issues.items()}
    result["issue_counts"] = {k: len(v) for k, v in issues.items()}

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=1)
    print(f"domains={len(dma)} content_pages={result['pages_total']}")
    print("issue_counts:", json.dumps(result["issue_counts"], ensure_ascii=False))
    print("links:", json.dumps(result.get("links", {}), ensure_ascii=False))
    if "db" in result:
        print("db:", json.dumps(result["db"], ensure_ascii=False)[:400])
    for k in ("dup_title_in_domain", "dup_content", "near_dup_title", "near_dup_content", "missing_title"):
        if issues.get(k):
            print(f"\n## {k} ({len(issues[k])})")
            for x in issues[k][:8]:
                print(" ", x)
    if args.out:
        print("\nfull json ->", args.out)


if __name__ == "__main__":
    sys.exit(main())
