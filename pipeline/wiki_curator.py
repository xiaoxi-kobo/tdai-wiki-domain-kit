#!/usr/bin/env python3
"""wiki_curator.py — 域库周度体检（零模型调用，支持冻结大域模式）。

每周跑一次，只报告不改写（健康时静默无输出，适合 cron no_agent）：
  1. 空库（0 页）或非 ready 异常态；
  2. summary 缺失或超 250 字（会被 TDAI 内核截断，影响原生自动注入）；
  3. 页数超 max_pages 提醒（冻结域模式下仅提示整理/归档，不建议拆物理域）；
  4. 绑定漂移：agent 实际绑的 llm_wiki 与 domain_map.bind 不一致（全量翻页防截断）；
  5. raw 源堆积（>=3 个未消化 uploaded 文件）；
  6. 本地 inbox 暂存积压提醒。

配置方式（均走环境变量，不在代码里硬编码）：
  - TDAI_DOMAIN_MAP：域注册表路径
  - TDAI_AGENTS_JSON：可选 JSON 映射 `{"agt-xxx": "助手名"}`；省略时自动取 domain_map 中 bind 并集
  - TDAI_INBOX_DIR：本地 inbox 目录（用于统计未处理积压）

用法：
  ./wiki_curator.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PIPE_DIR = Path(__file__).resolve().parent
MCP_DIR = Path(os.environ.get("TDAI_MCP_DIR") or (PIPE_DIR.parent / "mcp"))
for p in (str(PIPE_DIR), str(MCP_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import kb  # noqa: E402
import wlib  # noqa: E402

MAP_PATH = os.environ.get("TDAI_DOMAIN_MAP") or os.path.expanduser("~/.config/tdai-wiki/domain_map.json")


def load_agents(doms: dict) -> dict[str, str]:
    raw = os.environ.get("TDAI_AGENTS_JSON", "").strip()
    if raw:
        try:
            p = Path(raw)
            obj = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else json.loads(raw)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items()}
        except Exception:
            pass
    agents: dict[str, str] = {}
    for cfg in doms.values():
        for ag in cfg.get("bind") or []:
            agents[str(ag)] = str(ag)
    return agents


def fetch_bindings(agent: str) -> list[str]:
    return [i["asset_id"] for i in kb._list_bindings(agent) if i.get("asset_type") == "llm_wiki" and i.get("asset_id")]


def main() -> int:
    doms = json.loads(Path(MAP_PATH).read_text(encoding="utf-8"))
    frozen = wlib.freeze_domains_enabled()
    problems: list[str] = []

    for slug, cfg in doms.items():
        wid = cfg.get("wiki_id")
        if not wid:
            problems.append(f"{slug}: domain_map 里没有 wiki_id")
            continue
        try:
            info = kb.call("/wiki/get", {"wiki_id": wid}, auth=False)
        except SystemExit as e:
            problems.append(f"{slug}({wid}): 取不到元信息 {e}")
            continue
        status = info.get("status") or ""
        name = info.get("name") or slug
        if status == "processing":
            continue
        if status != "ready":
            problems.append(f"{slug}「{name}」: status={status}（需排查或重跑编译）")
            continue

        pages = int(info.get("page_count") or 0)
        cap = int(cfg.get("max_pages") or 60)
        if pages == 0:
            problems.append(f"{slug}「{name}」: 0 页（建了没内容）")
        elif pages > cap:
            advice = "建议做页内去重归档或适当上调 max_pages" if frozen else "超过 max_pages"
            problems.append(f"{slug}「{name}」: {pages} 页 > max_pages {cap}（{advice}）")

        try:
            meta = kb.meta_call("/v3/knowledge/get", {"knowledge_id": wid})
            summary = (meta.get("summary") or "").strip()
        except SystemExit:
            summary = (info.get("summary") or "").strip()
        if not summary:
            problems.append(f"{slug}「{name}」: summary 为空（原生注入器缺少选择依据）")
        elif len(summary) > 250:
            problems.append(f"{slug}「{name}」: summary {len(summary)} 字 > 250，会被内核截断")

        try:
            raw_ls = kb.call("/wiki/raw/ls", {"wiki_id": wid}, auth=False).get("items") or []
            pending = [s for s in raw_ls if s.get("status") == "uploaded"]
            if len(pending) >= 3:
                problems.append(f"{slug}「{name}」: 待编译 raw 源堆积 {len(pending)} 个")
        except SystemExit:
            pass

    dom_wikis = {d.get("wiki_id") for d in doms.values() if d.get("wiki_id")}
    for ag, label in load_agents(doms).items():
        want = {d["wiki_id"] for d in doms.values() if d.get("wiki_id") and ag in (d.get("bind") or [])}
        try:
            have = set(fetch_bindings(ag))
        except SystemExit as e:
            problems.append(f"agent {label}({ag}): 拉取绑定失败 {e}")
            continue
        missing, extra = want - have, have - want
        # 共享域现在不绑给任何 AI（2026-12-30）；agent 自己名下的库不在 domain_map 里，不算「多绑」
        extra = {w for w in extra if w in dom_wikis}
        if missing:
            problems.append(f"{label}({ag}) 漏绑: {sorted(missing)}")
        if extra:
            problems.append(f"{label}({ag}) 多绑: {sorted(extra)}")

    inbox_dir = wlib.INBOX_DIR
    if inbox_dir.is_dir():
        backlog = list(inbox_dir.glob("*.json"))
        if len(backlog) >= 5:
            problems.append(f"inbox 暂存积压 {len(backlog)} 条（可用 wiki_inbox / inbox_ops.py retry-all 清理）")

    if problems:
        print(f"wiki 体检发现 {len(problems)} 个问题：")
        for p in problems:
            print("  -", p)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
