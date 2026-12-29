#!/usr/bin/env python3
"""backfill_split.py — 把已经推上去的超大源文件拆成小文件再重跑 ingest。

背景：ingest 的 generate 阶段 max_tokens=32768 会被 glm-5.3 的思考吃满
（finishReason=length、outputChars=0），源文件一大就「未生成任何合法 wiki 页」。
实测 prompt < ~6K tok 的库能成功，所以把源按 ## 小节拆薄。

用法：
  ./backfill_split.py --wiki wiki-xxxxxxxx --chunk 4 --dry-run
  ./backfill_split.py --all-failed --chunk 4
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kb  # noqa: E402

CONTAINER = os.environ.get("TDAI_CONTAINER", "tdai-memory-hub")
TEAM = os.environ.get("TDAI_TEAM_ID") or ""
OVER = "_oversize"
MAP = os.environ.get("TDAI_DOMAIN_MAP") or os.path.expanduser("~/.config/tdai-wiki/domain_map.json")


def sh(cmd: str) -> str:
    return subprocess.run(["sudo", "docker", "exec", CONTAINER, "sh", "-c", cmd],
                          capture_output=True, text=True, timeout=120).stdout


def read_raw(wiki: str) -> dict[str, str]:
    base = f"/data/knowledge/default/{TEAM}/{wiki}/raw/sources"
    names = [n for n in sh(f"ls -1 {base} 2>/dev/null").split("\n") if n.strip().endswith(".md")]
    out = {}
    for n in names:
        out[n] = sh(f"cat {base}/{n}")
    return out


def split_md(text: str, chunk: int, slug: str) -> list[tuple[str, str]]:
    """按 ## 小节切；每 chunk 节一个新文件，文件名带 -s01 序号。"""
    lines = text.split("\n")
    head, sections, cur = [], [], None
    for ln in lines:
        if ln.startswith("## "):
            if cur is not None:
                sections.append(cur)
            cur = [ln]
        elif cur is None:
            head.append(ln)
        else:
            cur.append(ln)
    if cur is not None:
        sections.append(cur)
    if not sections:
        return []
    head_txt = "\n".join(head).strip()
    files = []
    for i in range(0, len(sections), chunk):
        part = "\n".join("\n".join(s).strip() for s in sections[i:i + chunk])
        files.append((f"{slug}-p{i // chunk + 1:02d}.md", f"{head_txt}\n\n{part}\n"))
    return files


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wiki", action="append", default=[])
    ap.add_argument("--all-failed", action="store_true")
    ap.add_argument("--chunk", type=int, default=4)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    doms = json.load(open(MAP, encoding="utf-8"))
    targets = list(a.wiki)
    if a.all_failed:
        for slug, cfg in doms.items():
            wid = cfg.get("wiki_id")
            if not wid:
                continue
            info = kb.call("/wiki/get", {"wiki_id": wid}, auth=False)
            if (info.get("status") or "") != "ready":
                targets.append(wid)
    if not targets:
        raise SystemExit("没有要处理的 wiki")

    for wiki in targets:
        raw = read_raw(wiki)
        if not raw:
            print(f"{wiki}: raw 空，跳过")
            continue
        for name, text in raw.items():
            files = split_md(text, a.chunk, name[:-3])
            if len(files) <= 1:
                print(f"{wiki}/{name}: 只有 1 段，无需拆（{len(text)} 字）")
                continue
            print(f"{wiki}/{name}: {len(text)} 字 → {len(files)} 个文件")
            if a.dry_run:
                for fn, body in files:
                    print(f"   {fn}  {len(body)} 字")
                continue
            payload = [{"filename": fn, "content": body, "encoding": "utf8"} for fn, body in files]
            for i in range(0, len(payload), 10):  # 一次最多 10 个文件，超了 413
                kb.call("/wiki/raw/write", {"team_id": TEAM, "wiki_id": wiki,
                                            "files": payload[i:i + 10]}, auth=True)
            sh(f"mkdir -p /data/knowledge/default/{TEAM}/{wiki}/raw/{OVER} && "
               f"mv /data/knowledge/default/{TEAM}/{wiki}/raw/sources/{name} "
               f"/data/knowledge/default/{TEAM}/{wiki}/raw/{OVER}/")
            print(f"   已写 {len(files)} 个新源，旧文件挪到 raw/{OVER}/")
        if a.dry_run:
            continue
        try:
            kb.call("/wiki/ingest", {"wiki_id": wiki, "team_id": TEAM, "on_busy": "replace"}, auth=True)
            print(f"   ingest 已触发 {wiki}")
        except SystemExit as e:
            print(f"   ingest 失败 {wiki}: {e}")


if __name__ == "__main__":
    main()
