#!/usr/bin/env python3
"""conv2wiki.py — 把 L1 原子记忆分拣进 7 大域 wiki（2026-12-30 收口后的新模型）。

新模型（7 个冻结域，TDAI_FREEZE_DOMAINS=1）：

1. **personal 域**（个人知识库）— 只有本人能推进的东西：个人任务、计划、偏好、画像、待办，
   以及「双栖」条目的个人侧原文 + 背景。**写法保持原样**：raw/write `personal-<day>-<HHMM>.md` + 裸 ingest，
   不走统一网关 / 事务编译（个人库的数据形态与页面结构不变）。
2. **6 个共享域**（tech-stack / governance / projects / research / wealth / knowledge）—
   「是什么」类可复用事实：资产/服务/仓库/端点/配置/纪律/稳定结论，必须带来源。
   逐条经 mcp/router.py 的路由（精确标题/别名 → 语义 → BM25 → LLM）在共享域里选一域。
3. **同一条信息可以两边都写**：个人侧进 personal 域（保留人称与背景），
   共享侧经 router 选域（只留事实）。

共享域写入统一走 mcp/gateway.py（Merge Hint + 幂等 + 审计），写后触发 xchain 事务编译；
personal 域仍用原来的 raw/write + 裸 ingest。不再需要 --personal-wiki / --team-wiki。

用法：

  ./conv2wiki.py --dry-run                 # 只分拣 + 打印目标域，不写任何东西
  ./conv2wiki.py --apply                   # 经统一网关写 raw + 触发事务编译
  ./conv2wiki.py --apply --no-llm          # 判域不调模型（关键词/别名兜底）
  ./conv2wiki.py --apply --personal-only   # 只跑个人侧（每日 cron 用这个；团队侧归 domain_router）

依赖同目录 kb.py 的 fetch_l1，以及 mcp/ 下的网关与路由（TDAI_MCP_DIR）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

PIPE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PIPE_DIR))
import kb  # noqa: E402

# 统一写入网关 / 判域器所在的 mcp 目录（部署时由 TDAI_MCP_DIR 指定；repo 内是 ../mcp）
MCP_DIR = Path(os.environ.get("TDAI_MCP_DIR") or (PIPE_DIR / "mcp"))
if not MCP_DIR.is_dir():
    MCP_DIR = PIPE_DIR.parent / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

MAP_PATH = os.environ.get("TDAI_DOMAIN_MAP") or os.path.expanduser("~/.config/tdai-wiki-pipeline/domain_map.json")
PERSONAL_DOMAIN = "personal"
CHUNK = 4

CORE_URL = os.environ.get("CORE_URL", "http://127.0.0.1:8420")
STATE_PATH = Path(os.environ.get("CONV2WIKI_STATE", "~/.config/tdai-wiki/state.json")).expanduser()

# 基础设施关键词：命中即视为「与他相关的基础设施事实」→ 团队 wiki
INFRA_KEYWORDS = (
    "服务器", "容器", "端口", "部署", "运维", "备份", "恢复", "证书", "域名", "反代", "代理",
    "磁盘", "内存", "内核", "重启", "日志", "定时", "cron", "systemd", "ssh", "dns",
    "docker", "nginx", "systemctl", "proxy", "gateway", "agent", "llm", "plugin",
    "api key", "api_key", "鉴权", "数据库", "sqlite", "向量库", "插件", "仓库", "git",
    "webhook", "gateway", "端口映射", "frp", "tls", "https",
)

# 只有个人才有的类型（永远不会单独进团队）
PERSONAL_ONLY = {"persona", "work_task"}
# 天然偏基础设施的类型
FACT_TYPES = {"work_fact"}
PERSONAL_TITLE = {"persona": "画像与偏好", "instruction": "规则与约定", "work_task": "任务与计划",
                  "work_fact": "与我的相关事实", "episodic": "事件与结论"}


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


# ── 读 L1 ────────────────────────────────────────────────────────────────

def core_call(path: str, body: dict) -> dict:
    req = urllib.request.Request(
        CORE_URL + path, data=json.dumps(body).encode(),
        headers={"content-type": "application/json", "x-tdai-service-id": os.environ.get("SERVICE_ID", "default"),
                 "authorization": "Bearer " + os.environ.get("CORE_AUTH", "local")},
        method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        payload = json.loads(r.read() or b"{}")
    if payload.get("code") not in (0, None):
        raise SystemExit(f"{path} code={payload.get('code')} {payload.get('message')}")
    return payload.get("data") or {}


def fetch_l1(agent_id: str, user_id: str, team_id: str, since: str | None, limit: int) -> list[dict]:
    """拉 since 之后、最早的 limit 条 L1（created_at 升序）；limit<=0 表示不限条数。

    /v2/atomic/query 按 created_at 倒序返回（新→旧）。这里逐页往后翻、翻到
    created_at <= since 就停，所以 since 之后有多少条都能拿到；再按时间取「最早的」
    limit 条 —— 游标（= 本批最后一条 created_at）单调推进，不丢夹在中间的条目。
    """
    out: list[dict] = []
    offset = 0
    while True:
        page = core_call("/v2/atomic/query", {
            "agent_id": agent_id, "user_id": user_id, "team_id": team_id,
            "limit": 100, "offset": offset,
        })
        items = page.get("items") or []
        if not items:
            break
        offset += len(items)
        stop = False
        for i in items:
            if since and (i.get("created_at") or "") <= since:
                stop = True
                break
            out.append(i)
        if stop or len(items) < 100:
            break
    out.sort(key=lambda i: i.get("created_at") or "")
    if limit and limit > 0:
        out = out[:limit]
    return out


# ── 分拣 ────────────────────────────────────────────────────────────────

def is_infra(item: dict) -> bool:
    text = f"{item.get('content') or ''} {item.get('background') or ''}".lower()
    return any(k.lower() in text for k in INFRA_KEYWORDS)


def classify(item: dict) -> tuple[bool, bool]:
    """→ (进个人, 进团队)"""
    t = item.get("type") or "episodic"
    infra = is_infra(item)
    if t in PERSONAL_ONLY:
        return True, infra
    if t in FACT_TYPES:
        return infra, True          # 事实默认团队；若含基础设施关键词也留一份个人版
    if t == "instruction":
        return True, infra
    # episodic 及其他
    return True, infra


# ── LLM 分拣（默认路径；关键词只做兜底）─────────────────────────────────
# 关键词判不准时改用模型判断。JEV 是 TDAI 内置的
# 「System One」决策 provider（tokenhub.tencentmaas.com/v1/systemone），
# 不在 OpenCode Go 订阅池里（实测 model=jev → 400 isn't included），
# 所以这里用订阅池里的 glm-5.3-flash 做分拣（便宜、快、够用）。

SCOPE_SYSTEM = (
    "你是知识分拣器。判断每条记忆该进 personal 域还是共享域，只输出 JSON，不要解释。\n"
    "\n"
    "team = 共享域（tech-stack / governance / projects / research / wealth / knowledge）只收"
    "「是什么」类可复用事实：资产 / 服务 / 仓库 / 端点 / 配置 / 纪律 / 稳定结论，"
    "尽量给全三要素：是什么、做什么用、跑在哪（哪台机器 / 容器 / 端口 / 域名 / 路径 / 仓库地址）。"
    "典型：服务器上跑着哪些服务、每个服务的用途与端口、容器名与镜像、域名与反代关系、"
    "仓库地址与它承载的项目、投资纪律、研究结论。\n"
    "\n"
    "personal = personal 域（个人知识库）收：个人任务、计划、待办、偏好、画像、写作/关系/健康/"
    "投资决策、操作细节与排障过程、动机与理由、以及任何只有本人能推进的事。\n"
    "\n"
    "both = 同一条信息里既有「可复用的资产位置事实」又有「只属于我的细节/计划」，"
    "两部分都值得分别记录。\n"
    "\n"
    "howto = 操作方法 / 步骤 / 流程 / 命令序列 / 怎么运维 / 怎么排障 —— 这类归 skill，不进任何 wiki。\n"
    "\n"
    "skip = 寒暄、无信息量、重复、与两者无关。\n"
    "\n"
    "判据优先级：先问「这条讲的是怎么做的吗（步骤/流程/命令）」→ 是则 howto；"
    "再问「这条讲的是某个具体资产/服务/仓库在哪、干什么吗」→ 是则 team；"
    "再问「这条讲的是我要做什么、我怎么想、我的偏好或过程吗」→ 是则 personal；都给 yes 就 both。\n"
    "\n"
    '输出格式：{"items":[{"id":"<原样照抄>","scope":"personal|team|both|skip","why":"≤15字"}]}'
)

SCOPE_MODEL_DEFAULT = "glm-5.3-flash"


def _parse_json_loose(text: str) -> dict:
    """模型偶尔会包 ```json 或加前后缀，尽量捞出第一个 JSON 对象。"""
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\n?", "", t)
        t = re.sub(r"\n?```$", "", t)
    start, end = t.find("{"), t.rfind("}")
    if start >= 0 and end > start:
        t = t[start:end + 1]
    return json.loads(t)


def classify_llm_batch(batch: list[dict]) -> dict[str, str]:
    """一批（≤10 条）→ {id: scope}。失败抛异常由调用方兜底。"""
    payload = "\n".join(
        f'[{it.get("id")}] type={it.get("type") or "episodic"}｜{it.get("content") or ""}'
        + (f'｜背景：{it.get("background")}' if it.get("background") else "")
        for it in batch
    )
    model = os.environ.get("CONV2WIKI_SCOPE_MODEL") or SCOPE_MODEL_DEFAULT
    raw = llm_chat(SCOPE_SYSTEM, f"共 {len(batch)} 条：\n\n{payload}", model=model, max_tokens=12000)
    data = _parse_json_loose(raw)
    out: dict[str, str] = {}
    for row in data.get("items") or []:
        rid, scope = row.get("id"), (row.get("scope") or "").strip().lower()
        if rid and scope in ("personal", "team", "both", "skip", "howto"):
            out[str(rid)] = scope
    if len(out) < len(batch):
        missing = [it.get("id") for it in batch if str(it.get("id")) not in out]
        log(f"  分拣批次缺 {len(missing)} 条结果，缺的回落关键词判定")
    return out


def classify_all(items: list[dict], mode: str = "llm") -> dict[str, str]:
    """→ {id: personal|team|both|skip}。mode=keyword 时完全走旧规则。"""
    result: dict[str, str] = {}
    if mode == "keyword":
        for it in items:
            p, t = classify(it)
            result[str(it.get("id"))] = "both" if (p and t) else ("personal" if p else ("team" if t else "skip"))
        return result

    BATCH = 10
    for i in range(0, len(items), BATCH):
        batch = items[i:i + BATCH]
        try:
            got = classify_llm_batch(batch)
        except Exception as e:  # noqa: BLE001 — 单批失败不影响整轮
            log(f"  批次 {i // BATCH + 1} LLM 分拣失败，回落关键词：{e}")
            got = {}
        for it in batch:
            rid = str(it.get("id"))
            if rid in got:
                result[rid] = got[rid]
            else:
                p, t = classify(it)
                result[rid] = "both" if (p and t) else ("personal" if p else ("team" if t else "skip"))
    return result


# ── 生成 md ──────────────────────────────────────────────────────────────

def agent_label(agent_id: str) -> str:
    """agent_id → 可读名字。主 agent 用 DEFAULT_AGENT_LABEL；其他 AI 的名字由用户在 config 里补。"""
    cfg = Path(os.environ.get("CONV2WIKI_AGENTS", "~/.config/tdai-wiki/agents.json")).expanduser()
    if cfg.is_file():
        try:
            m = json.loads(cfg.read_text())
            if agent_id in m:
                return m[agent_id]
        except json.JSONDecodeError:
            pass
    return os.environ.get("DEFAULT_AGENT_LABEL", "assistant") if agent_id == os.environ.get("MY_AGENT_ID", "") else agent_id


def build_personal_md(items: list[dict], day: str) -> str:
    """个人版：保留人称与背景，按类型分组。"""
    groups: dict[str, list[dict]] = defaultdict(list)
    for i in items:
        groups[i.get("type") or "episodic"].append(i)
    lines = [
        "---", f"title: 个人知识与计划 {day}", "source_type: personal", f"date: {day}", "visibility: private", "---",
        "", f"# 个人知识与计划 · {day}", "",
        "> 采集自与 AI 助手的对话（L1 原子记忆）。保留人称、背景与计划细节，仅供本人查阅。", "",
    ]
    for t in ("work_task", "instruction", "persona", "work_fact", "episodic"):
        if t not in groups:
            continue
        lines.append(f"## {PERSONAL_TITLE.get(t, t)}")
        lines.append("")
        for it in groups[t]:
            content = (it.get("content") or "").strip()
            bg = (it.get("background") or "").strip()
            lines.append(f"- {content}")
            if bg:
                lines.append(f"  - 背景：{bg}")
        lines.append("")
    return "\n".join(lines)


def build_team_md_rules(items: list[dict], day: str, agent_id: str, session: str) -> str:
    """团队版（无 LLM 兜底）：去人称 + 来源块。"""
    label = agent_label(agent_id)
    lines = [
        "---", f"title: 基础设施事实与运维结论 {day}", "source_type: conversation", f"date: {day}",
        f"agent: {agent_id}", "---", "",
        f"# 基础设施事实与运维结论 · {day}", "",
        f"> **来源**：{label}（AI 助手，`{agent_id}`）；原始会话 `{session}`；采集时间 {day}。",
        "> 本页为对话沉淀的可复用运维事实，已剔除个人隐私与个人计划。", "",
    ]
    for it in items:
        content = (it.get("content") or "").strip()
        content = re.sub(r"\b(我|我的|我们)\b", "", content)
        lines.append(f"- {content}（来源：{label} / 记忆 id `{it.get('id')}`）")
    lines.append("")
    return "\n".join(lines)


def build_team_md_llm(items: list[dict], day: str, agent_id: str, session: str) -> str:
    """团队版（LLM 改写）：去人称、只留可复用内容、保留来源。失败自动回落规则版。"""
    label = agent_label(agent_id)
    bullet = "\n".join(
        f"[{it.get('id')}] type={it.get('type')}\n内容：{it.get('content')}\n背景：{it.get('background') or '-'}"
        for it in items)
    system = (
        "你是基础设施资产清单整理助手。把给定的记忆条目整理成一篇**团队资产/服务/仓库清单**。\n"
        "只写这三类事实，每条尽量给出三要素：\n"
        "1) 是什么（服务名 / 容器名 / 镜像 / 仓库名）；\n"
        "2) 做什么用（一句话职责）；\n"
        "3) 跑在哪（主机 / 端口 / 域名 / 挂载路径 / 仓库地址）。\n"
        "硬性要求：\n"
        "- 不收操作过程、排障细节、命令步骤、决策理由、个人计划与偏好（这些属于个人 wiki，不要写进来）；\n"
        "- 一律去人称、去隐私，写成陈述句；\n"
        "- 用 markdown：先一段「概览」，再按 服务 / 容器与镜像 / 域名与端口 / 仓库 分节，能用表格就用表格；\n"
        "- 每条结论后面用括号标注来源，格式（来源：<AI 名字> / 记忆 id）；\n"
        "- 不要编造条目里没有的内容；只输出正文，不要 frontmatter。"
    )
    prompt = (f"AI 名字：{label}（agent {agent_id}）\n会话：{session}\n日期：{day}\n\n以下是记忆条目：\n\n{bullet}")
    try:
        text = llm_chat(system, prompt)
    except Exception as e:  # noqa: BLE001 — 任何失败都回落规则版，不让流水线中断
        log(f"LLM 改写失败，回落规则版：{e}")
        return build_team_md_rules(items, day, agent_id, session)
    header = [
        "---", f"title: 基础设施事实与运维结论 {day}", "source_type: conversation", f"date: {day}",
        f"agent: {agent_id}", "---", "",
        f"> **来源**：{label}（AI 助手，`{agent_id}`）；原始会话 `{session}`；采集时间 {day}。", "",
    ]
    return "\n".join(header) + text.strip() + "\n"


def _dotenv(name: str) -> str:
    """从 TDAI 部署 .env 里取一个值（避免在命令行里出现密钥）。"""
    for cand in (os.environ.get("TDAI_ENV_FILE", ""), ".env"):
        if not cand:
            continue
        p = Path(cand)
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def llm_chat(system: str, prompt: str, model: str | None = None, max_tokens: int = 30000) -> str:
    # 注意：不要读通用名 LLM_API_KEY / LLM_BASE_URL —— 宿主环境里可能已有别的值（实测踩过 401）。
    # 覆盖一律用 CONV2WIKI_LLM_* 前缀，默认从 TDAI 部署 .env 取。
    base = (os.environ.get("CONV2WIKI_LLM_BASE_URL") or _dotenv("MEMORY_LLM_BASE_URL")).rstrip("/")
    key = os.environ.get("CONV2WIKI_LLM_API_KEY") or _dotenv("MEMORY_LLM_API_KEY")
    model = model or os.environ.get("CONV2WIKI_LLM_MODEL") or _dotenv("KNOWLEDGE_LLM_MODEL") or "glm-5.3"
    if not base or not key:
        raise SystemExit("缺 LLM_BASE_URL / LLM_API_KEY（从 .env 注入）")
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        "max_tokens": max_tokens, "temperature": 0.3,
    }
    req = urllib.request.Request(base + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json", "authorization": "Bearer " + key,
                                          "user-agent": "tdai-conv2wiki/0.1"}, method="POST")
    with urllib.request.urlopen(req, timeout=1200) as r:
        payload = json.loads(r.read())
    if "error" in payload:
        raise SystemExit(str(payload["error"])[:200])
    return ((payload.get("choices") or [{}])[0].get("message") or {}).get("content") or ""


# ── 状态游标 ─────────────────────────────────────────────────────────────

def load_state() -> dict:
    if STATE_PATH.is_file():
        try:
            return json.loads(STATE_PATH.read_text())
        except json.JSONDecodeError:
            pass
    return {"cursor": None, "pushed_ids": []}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2))


# ── 主流程 ──────────────────────────────────────────────────────────────

def _sync_wlib_env(team: str, user: str) -> None:
    """让共享的 wlib 使用与 L1 拉取一致的域注册表与身份。"""
    import wlib

    if MAP_PATH and Path(MAP_PATH).is_file():
        wlib.DOMAIN_MAP = Path(MAP_PATH)
    if team:
        wlib.TEAM = team
    if user:
        wlib.USER = user


def _fallback_title(text: str) -> str:
    first = (text.splitlines() or [""])[0].split("。")[0].strip()
    return first[:40] or "未命名事实"


def _chunked(seq: list, n: int) -> list[list]:
    return [seq[i:i + n] for i in range(0, len(seq), n)] or []


def _build_shared_md(domain_cfg: dict, items: list[dict], day: str, label: str, session: str) -> str:
    lines = [
        f"# {domain_cfg['name']} · 对话沉淀 {day}",
        "",
        f"> 来源：{label}（L1 自动分拣）；原始会话 {session}；采集时间 {day}。",
        "> 本文件只收「是什么」类可复用事实，操作步骤与排障过程留在个人知识库 / skill。",
        "",
    ]
    for it in items:
        body = (it.get("content") or "").strip()
        lines += [
            f"## {it.get('_title') or _fallback_title(body)}", "",
            body, "",
            f"（来源：{label} / {it.get('id')}）", "",
        ]
    return "\n".join(lines)


def _trigger_compile() -> bool:
    """脱离终端拉起 mcp/xchain.py（快照→ingest→QA→失败回滚）。"""
    xchain = MCP_DIR / "xchain.py"
    if not xchain.is_file():
        log(f"未找到 {xchain}，跳过立即编译（交给 compile_pending）")
        return False
    log_path = MCP_DIR / "compile_tx_worker.log"
    lf = open(log_path, "a", encoding="utf-8")
    try:
        subprocess.Popen(
            [sys.executable, str(xchain)], stdin=subprocess.DEVNULL, stdout=lf, stderr=lf,
            start_new_session=True, cwd=str(MCP_DIR),
        )
        return True
    finally:
        lf.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="L1 记忆 → 7 大域 wiki（personal 域 + 统一路由到共享域）")
    ap.add_argument("--apply", action="store_true", help="经统一网关写 wiki 并触发事务编译")
    ap.add_argument("--dry-run", action="store_true", help="只打印分拣结果与目标域，不写任何东西")
    ap.add_argument("--no-llm", action="store_true", help="判域不调模型（关键词/别名兜底）")
    ap.add_argument("--personal-only", action="store_true",
                    help="只跑个人侧（原路径写私有个人 wiki）；共享域改由 MCP 主动写入")
    ap.add_argument("--personal-wiki", default=os.environ.get("TDAI_PRIVATE_PERSONAL_WIKI_ID", "").strip(),
                    help="显式指定私有个人 wiki_id（默认读 $TDAI_PRIVATE_PERSONAL_WIKI_ID，与共享 domain_map 隔离）")
    ap.add_argument("--classifier", default=os.environ.get("CONV2WIKI_CLASSIFIER", "llm"),
                    choices=["llm", "keyword"], help="分拣方式：llm（默认，模型判断）/ keyword（旧规则兜底）")
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--since", default=None, help="ISO 时间，只处理此后的记忆（默认用本地游标）")
    ap.add_argument("--all", action="store_true", help="忽略游标，全量重跑")
    ap.add_argument("--agent", default=os.environ.get("MY_AGENT_ID", ""))
    ap.add_argument("--user", default=os.environ.get("TDAI_USER_ID", ""))
    ap.add_argument("--team", default=os.environ.get("TEAM_ID") or os.environ.get("TDAI_TEAM_ID") or "")
    ap.add_argument("--session", default=os.environ.get("SESSION_LABEL", "agent:main"))
    a = ap.parse_args()

    state = load_state()
    since = a.since or (None if a.all else state.get("cursor"))
    items = fetch_l1(a.agent, a.user, a.team, since, a.limit)
    # 幂等：跳过已推过的记忆 id
    known = set(state.get("pushed_ids") or [])
    fresh = [i for i in items if i.get("id") not in known]
    log(f"L1 拉取 {len(items)} 条，其中新条目 {len(fresh)} 条（游标 {since or '全量'}）")
    if not fresh:
        print("没有新记忆，什么都不用做。")
        return

    personal, team, dual, howto = [], [], [], []
    scopes = classify_all(fresh, a.classifier)
    skipped = 0
    for it in fresh:
        sc = scopes.get(str(it.get("id")), "personal")
        if sc == "both":
            dual.append(it)
        elif sc == "team":
            team.append(it)
        elif sc == "personal":
            personal.append(it)
        elif sc == "howto":
            howto.append(it)
        else:
            skipped += 1
    log(f"分拣（{a.classifier}）：个人 {len(personal)} / 团队 {len(team)} / 两边 {len(dual)} / 归 skill {len(howto)} / 跳过 {skipped}")
    if howto:
        log("  ↓ 以下属「怎么做」，不进 wiki，留给 skill 沉淀：")
        for it in howto[:15]:
            log(f"    - {str(it.get('content') or '')[:60]}…")

    day = (fresh[-1].get("created_at") or "")[:10] or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    p_items = personal + dual
    t_items = [] if a.personal_only else (team + dual)

    # 新模型：个人侧 → personal 域；团队侧 → 统一判域器在 6 个共享域里选（排除 personal）
    import gateway  # noqa: E402
    import router as mcp_router  # noqa: E402
    import wlib  # noqa: E402

    _sync_wlib_env(a.team, a.user)
    domains = wlib.domains()
    personal_wid = (a.personal_wiki or "").strip() or (domains.get(PERSONAL_DOMAIN) or {}).get("wiki_id", "")
    if not personal_wid:
        raise SystemExit(f"未指定私人个人 wiki（传 --personal-wiki 或配 $TDAI_PRIVATE_PERSONAL_WIKI_ID，或 domain_map 含 {PERSONAL_DOMAIN}）")

    by_domain: dict[str, list[dict]] = defaultdict(list)
    unsure: list[dict] = []
    for it in t_items:
        body = (it.get("content") or "").strip()
        title = _fallback_title(body)
        r = mcp_router.route(title, body, body[:120], use_llm=not a.no_llm, exclude=[PERSONAL_DOMAIN])
        row = dict(it, _title=title, _route=r)
        if r.get("domain"):
            by_domain[r["domain"]].append(row)
        else:
            unsure.append(row)

    label = agent_label(a.agent or "")
    if a.dry_run or not a.apply:
        print(f"=== personal 域（{len(p_items)} 条）===")
        if p_items:
            print(build_personal_md(p_items, day)[:1800])
        for slug, its in sorted(by_domain.items()):
            print(f"\n=== 共享域 {slug}（{len(its)} 条）===")
            print(_build_shared_md(domains[slug], its, day, label, a.session)[:1200])
        if unsure:
            print(f"\n=== 判不准 → inbox（{len(unsure)} 条）===")
            for u in unsure[:10]:
                print(f"  - [{u.get('id')}] {u.get('_title')} ({(u.get('_route') or {}).get('why')})")
        print("\n（dry-run：未写入任何东西。加 --apply 才会经统一网关写入并触发编译）")
        return

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    pushed = 0

    # 个人侧：坚持原方式——直写 personal 域 raw 源 + 裸 ingest（不进统一网关 / 事务编译）
    if p_items:
        md = build_personal_md(p_items, day)
        p_wid = personal_wid
        p_name = f"personal-{day}-{datetime.now(timezone.utc).strftime('%H%M')}.md"
        kb.call("/wiki/raw/write", {"team_id": a.team, "wiki_id": p_wid,
                                    "files": [{"filename": p_name, "content": md, "encoding": "utf8"}]}, auth=True)
        log(f"已推 personal 私有源 {p_name} -> {p_wid}")
        try:
            kb.call("/wiki/ingest", {"wiki_id": p_wid, "team_id": a.team, "on_busy": "replace"}, auth=True)
            log("已触发 personal ingest")
        except SystemExit as e:
            log(f"personal ingest 跳过：{e}")
        pushed += 1

    for slug, its in by_domain.items():
        cfg = domains[slug]
        for n, ch in enumerate(_chunked(its, CHUNK)):
            md = _build_shared_md(cfg, ch, day, label, a.session)
            ids = ",".join(str(x.get("id")) for x in ch)
            gateway.write_document(
                title=" / ".join(str(x.get("_title") or "") for x in ch if x.get("_title"))[:80] or cfg["name"],
                content=md,
                author=label,
                summary="；".join(str(x.get("_title") or "") for x in ch)[:300],
                domain=slug,
                filename=f"l1-{slug}-{stamp}-{n + 1}.md",
                source_kind="l1",
                idempotency_key=f"l1-{slug}-" + hashlib.md5(ids.encode()).hexdigest()[:30],
                use_llm=False,
                use_ks_search=False,
            )
            pushed += 1
        log(f"已推共享域 {slug} ← {len(its)} 条")

    if unsure:
        for u in unsure:
            gateway._save_to_inbox(
                title=u.get("_title") or _fallback_title(str(u.get("content") or "")),
                summary=str(u.get("content") or "")[:120],
                author=label,
                content=str(u.get("content") or ""),
                route_result=u.get("_route") or {},
                trace={},
                source_kind="l1",
            )
        log(f"判不准 {len(unsure)} 条 → inbox")

    if pushed and not a.personal_only:
        ok = _trigger_compile()
        log(f"写入 {pushed} 个源文件，已触发事务编译 xchain（ok={ok}）")

    state["cursor"] = fresh[-1].get("created_at")
    state["pushed_ids"] = (state.get("pushed_ids") or []) + [i["id"] for i in fresh][-2000:]
    save_state(state)
    log(f"游标推进到 {state['cursor']}，记下 {len(fresh)} 条 id")


if __name__ == "__main__":
    main()
