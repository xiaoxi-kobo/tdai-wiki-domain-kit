#!/usr/bin/env python3
"""wlib.py — tdai-mcp 与统一写入网关的共享底层：knowledge API / LLM / Embedding / Frontmatter / 域映射 / 审计。

给 server.py（MCP 服务）、gateway.py（统一写入网关）、router.py（判域）、semantic_index.py（侧车索引）、
xcompile.py / xworker.py（编译事务）以及 pipeline/domain_router.py 共用。
所有路径与端点均可由环境变量或 .env 覆盖（便于部署与单测隔离）。
"""
from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

BASE = Path(__file__).resolve().parent
ENV_FILE = Path(os.environ.get("TDAI_ENV_FILE") or ".env")
DOMAIN_MAP = Path(os.environ.get("TDAI_DOMAIN_MAP") or (BASE / "domain_map.json"))
STATE_DIR = Path(os.environ.get("TDAI_STATE_DIR") or (BASE / "state"))
JOBS_DIR = STATE_DIR / "jobs"
INBOX_DIR = Path(os.environ.get("TDAI_INBOX_DIR") or (BASE / "inbox"))
SNAPS_DIR = Path(os.environ.get("TDAI_SNAPS_DIR") or (BASE / "snapshots"))
BACKUP_DIR = Path(os.environ.get("TDAI_BACKUP_DIR") or (BASE / "backups"))
LOCK_FILE = STATE_DIR / "compile.lock"
TX_LOG = BASE / "compile_tx.log"
AUDIT_FILE = BASE / "write_audit.jsonl"
TOPIC_INDEX = STATE_DIR / "topic_index.json"
SEMANTIC_DB = STATE_DIR / "semantic_index.db"

KNOW = os.environ.get("TDAI_KS_URL") or "http://127.0.0.1:8424/v3"
TEAM = os.environ.get("TDAI_TEAM_ID") or ""
USER = os.environ.get("TDAI_USER_ID") or ""
WIKI_DATA_ROOT = Path(os.environ.get("TDAI_WIKI_DATA_ROOT") or (BASE / "knowledge-data"))
KNOWLEDGE_DB = Path(os.environ.get("TDAI_KNOWLEDGE_DB") or (BASE / "knowledge.db"))

STRUCT_NAMES = {"index.md", "log.md", "purpose.md", "schema.md", "overview.md"}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _touch_dirs() -> None:
    for d in (STATE_DIR, JOBS_DIR, INBOX_DIR, SNAPS_DIR, BACKUP_DIR):
        d.mkdir(parents=True, exist_ok=True)


def log(msg: str, path: Path | None = None) -> None:
    target = Path(path) if path is not None else TX_LOG
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as f:
            f.write(f"{now_iso()} {msg}\n")
    except Exception:
        pass


def audit(rec: dict) -> None:
    try:
        AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now_iso(), **rec}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def backup_text(kind: str, label: str, content: str) -> str:
    """将删除或覆盖前的原文写入本地备份目录，返回备份路径。"""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", label)[:80]
    p = BACKUP_DIR / f"{ts}-{kind}-{safe}"
    p.write_text(content or "", encoding="utf-8")
    return str(p)


def dotenv(name: str) -> str:
    env = os.environ.get(name)
    if env:
        return env.strip()
    try:
        for line in ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return ""


def env_bool(name: str, default: bool = False) -> bool:
    raw = dotenv(name)
    if not raw:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def freeze_domains_enabled() -> bool:
    """是否冻结物理域（禁止自动新建物理 wiki，默认开启以防域数量膨胀）。"""
    return env_bool("TDAI_FREEZE_DOMAINS", default=True)


class KErr(RuntimeError):
    """knowledge 服务业务错误。"""

    def __init__(self, code, message, data=None, http=None):
        super().__init__(f"knowledge error code={code} http={http}: {message}")
        self.code = code
        self.message = message
        self.data = data
        self.http = http


def key() -> str:
    k_ = os.environ.get("KNOWLEDGE_SERVICE_KEY", "").strip() or dotenv("KNOWLEDGE_SERVICE_KEY")
    if not k_:
        raise RuntimeError("missing KNOWLEDGE_SERVICE_KEY (.env)")
    return k_


def k(sub: str, body: dict, auth: bool = False, timeout: int = 60) -> dict:
    headers = {
        "Content-Type": "application/json",
        "x-tdai-service-id": os.environ.get("SERVICE_ID", "default"),
    }
    if auth:
        headers["Authorization"] = "Bearer " + key()
    req = urllib.request.Request(
        KNOW.rstrip("/") + sub,
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers=headers,
        method="POST",
    )
    http = None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            http = r.status
            payload = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        http = e.code
        raw = e.read().decode(errors="ignore")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"code": e.code, "message": raw[:400]}
    if payload.get("code") not in (0, None):
        raise KErr(payload.get("code"), payload.get("message"), payload.get("data"), http)
    return payload.get("data") or {}


def domains() -> dict:
    return json.loads(DOMAIN_MAP.read_text(encoding="utf-8"))


def wid(slug: str) -> str:
    m = domains()
    if slug not in m:
        raise ValueError(f"unknown domain '{slug}'; valid: {', '.join(m.keys())}")
    return m[slug]["wiki_id"]


def router_model() -> str:
    return dotenv("ROUTER_MODEL") or dotenv("MEMORY_LLM_MODEL") or "glm-5.3-flash"


def llm_chat(
    system: str,
    prompt: str,
    model: str | None = None,
    max_tokens: int = 12000,
    timeout: int = 180,
    temperature: float = 0.2,
) -> str:
    base = (dotenv("MEMORY_LLM_BASE_URL") or "").rstrip("/")
    k_ = dotenv("MEMORY_LLM_API_KEY")
    model = model or router_model()
    if not base or not k_:
        raise RuntimeError("missing MEMORY_LLM_BASE_URL / MEMORY_LLM_API_KEY")
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={
            "content-type": "application/json",
            "authorization": "Bearer " + k_,
            "user-agent": "tdai-wiki-router/2.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = json.loads(r.read())
    if "error" in payload:
        raise RuntimeError(str(payload["error"])[:300])
    return ((payload.get("choices") or [{}])[0].get("message") or {}).get("content") or ""


def embedding_config() -> dict[str, Any] | None:
    """读取 OpenAI 兼容的 Embedding 配置；未配置或显式禁用时返回 None。"""
    if env_bool("TDAI_DISABLE_EMBEDDINGS", default=False):
        return None
    base = (dotenv("TDAI_EMBEDDING_BASE_URL") or dotenv("MEMORY_EMBEDDING_BASE_URL") or "").rstrip("/")
    api_key = dotenv("TDAI_EMBEDDING_API_KEY") or dotenv("MEMORY_EMBEDDING_API_KEY") or ""
    model = dotenv("TDAI_EMBEDDING_MODEL") or dotenv("MEMORY_EMBEDDING_MODEL") or ""
    if not (base and api_key and model):
        return None
    try:
        req_dim = int(dotenv("TDAI_EMBEDDING_DIMENSIONS") or dotenv("MEMORY_EMBEDDING_DIMENSIONS") or 0)
    except ValueError:
        req_dim = 0
    try:
        store_dim = int(dotenv("TDAI_EMBEDDING_STORE_DIM") or 512)
    except ValueError:
        store_dim = 512
    send_dim = env_bool("MEMORY_EMBEDDING_SEND_DIMENSIONS", default=False)
    return {
        "base_url": base,
        "api_key": api_key,
        "model": model,
        "request_dimensions": req_dim if req_dim > 0 else None,
        "store_dim": max(32, store_dim),
        "send_dimensions": send_dim,
    }


def l2_normalize(vec: list[float], max_dim: int | None = None) -> list[float]:
    if max_dim and max_dim > 0 and len(vec) > max_dim:
        vec = vec[:max_dim]
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 1e-12:
        return [0.0] * len(vec)
    inv = 1.0 / norm
    return [float(x) * inv for x in vec]


def embed_texts(texts: list[str], timeout: int = 30) -> tuple[str, list[list[float]]] | None:
    """批量获取文本向量（OpenAI 兼容 /embeddings）；返回 (model, normalized_vectors) 或 None。"""
    cfg = embedding_config()
    if not cfg or not texts:
        return None
    cleaned = [(t or "").strip()[:2000] or "empty" for t in texts]
    body: dict[str, Any] = {"model": cfg["model"], "input": cleaned}
    if cfg["send_dimensions"] and cfg["request_dimensions"]:
        body["dimensions"] = cfg["request_dimensions"]
    req = urllib.request.Request(
        cfg["base_url"] + "/embeddings",
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={
            "content-type": "application/json",
            "authorization": "Bearer " + cfg["api_key"],
            "user-agent": "tdai-wiki-index/2.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = json.loads(r.read().decode() or "{}")
    if "error" in payload:
        raise RuntimeError(str(payload["error"])[:300])
    rows = payload.get("data") or []
    rows.sort(key=lambda item: int(item.get("index", 0)))
    if len(rows) != len(cleaned):
        raise RuntimeError(f"embedding count mismatch: got {len(rows)}, want {len(cleaned)}")
    store_dim = cfg["store_dim"]
    vecs = [l2_normalize([float(x) for x in (row.get("embedding") or [])], max_dim=store_dim) for row in rows]
    return cfg["model"], vecs


def parse_json_loose(text: str):
    """从 LLM 输出里抠出第一个 JSON 对象/数组（容忍 ```json 围栏与前后废话）。"""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S)
    try:
        return json.loads(t)
    except Exception:
        pass
    for m in re.finditer(r"[\{\[]", t):
        for end in range(len(t), m.start(), -1):
            cand = t[m.start():end]
            if cand[-1] not in "}]":
                continue
            try:
                return json.loads(cand)
            except Exception:
                continue
    raise ValueError("no json object found in LLM output")


def norm_title(s: str) -> str:
    """标题归一化（判重/查同题用）：小写、去空白与常见标点。"""
    return re.sub(r"[\s\-—_/（）()【】\[\]·・、,，.。:：;；?!？！'\"“”‘’\\|]+", "", (s or "").lower())


def slugify(s: str, max_len: int = 80) -> str:
    x = re.sub(r"[^\w\u4e00-\u9fff\- ]+", "-", (s or "").strip())
    x = re.sub(r"[\s_]+", "-", x).strip("-")
    x = re.sub(r"-{2,}", "-", x).lower()
    return x[:max_len]


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """轻量解析 YAML frontmatter（支持标量、inline 列表、缩进列表；无外部 yaml 依赖）。"""
    fm: dict[str, Any] = {}
    body = text or ""
    if not body.startswith("---"):
        return fm, body
    m_end = re.search(r"\r?\n---(?:\r?\n|$)", body[3:])
    if not m_end:
        return fm, body
    raw = body[3: 3 + m_end.start()]
    rest = body[3 + m_end.end():]
    key = None
    for line in raw.splitlines():
        if re.match(r"^\s*-\s+", line) and key:
            if not isinstance(fm.get(key), list):
                fm[key] = []
            val = re.sub(r"^\s*-\s+", "", line).strip().strip('"').strip("'")
            if val:
                fm[key].append(val)
            continue
        m = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if m:
            key, val = m.group(1), m.group(2).strip()
            if val == "":
                fm[key] = []
            elif val.startswith("[") and val.endswith("]"):
                try:
                    fm[key] = json.loads(val.replace("'", '"'))
                except Exception:
                    fm[key] = [x.strip().strip('"').strip("'") for x in val[1:-1].split(",") if x.strip()]
            elif val.lower() in ("true", "false"):
                fm[key] = val.lower() == "true"
            else:
                fm[key] = val.strip('"').strip("'")
    return fm, rest


def _format_fm_scalar(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val)
    if any(ch in s for ch in (":", "#", "[", "]", "{", "}", ",", "\n", '"')) or s.strip() != s or not s:
        return json.dumps(s, ensure_ascii=False)
    return s


def dump_frontmatter(fm: dict[str, Any], body: str) -> str:
    """将 frontmatter dict + body 重新序列化为标准 Markdown。"""
    lines = ["---"]
    for k_, v in fm.items():
        if v is None:
            continue
        if isinstance(v, list):
            clean = [str(x).strip() for x in v if str(x).strip()]
            lines.append(f"{k_}: {json.dumps(clean, ensure_ascii=False)}")
        else:
            lines.append(f"{k_}: {_format_fm_scalar(v)}")
    lines.append("---")
    body_clean = (body or "").lstrip("\r\n")
    return "\n".join(lines) + "\n\n" + body_clean


def upsert_frontmatter(
    text: str,
    updates: dict[str, Any],
    *,
    remove_keys: set[str] | None = None,
) -> str:
    """在 Markdown frontmatter 中更新/合并字段（list 字段自动保序去重合并），不破坏正文。"""
    fm, body = parse_frontmatter(text)
    for k_, v in updates.items():
        if v is None:
            continue
        if isinstance(v, list):
            existing = fm.get(k_)
            base = list(existing) if isinstance(existing, list) else ([existing] if existing else [])
            seen = {norm_title(str(x)) or str(x).strip().lower() for x in base if str(x).strip()}
            for item in v:
                s = str(item).strip()
                key_s = norm_title(s) or s.lower()
                if s and key_s not in seen:
                    base.append(s)
                    seen.add(key_s)
            fm[k_] = base
        else:
            fm[k_] = v
    for rk in remove_keys or ():
        fm.pop(rk, None)
    return dump_frontmatter(fm, body)
