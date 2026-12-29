#!/usr/bin/env python3
"""wlib.py — tdai-mcp 共享底层：knowledge API / LLM / 域映射 / 审计。

给 server.py（MCP 服务）、router.py（判域）、xcompile.py / xworker.py（编译事务）共用。
所有硬编码路径可用环境变量覆盖（测试时指向临时 domain_map / 临时 wiki）。
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
ENV_FILE = Path(os.environ.get("TDAI_ENV_FILE") or ".env")
DOMAIN_MAP = Path(os.environ.get("TDAI_DOMAIN_MAP") or (BASE / "domain_map.json"))
STATE_DIR = BASE / "state"
JOBS_DIR = STATE_DIR / "jobs"
INBOX_DIR = BASE / "inbox"
SNAPS_DIR = BASE / "snapshots"
LOCK_FILE = STATE_DIR / "compile.lock"
TX_LOG = BASE / "compile_tx.log"
AUDIT_FILE = BASE / "write_audit.jsonl"
TOPIC_INDEX = STATE_DIR / "topic_index.json"

KNOW = os.environ.get("TDAI_KS_URL") or "http://127.0.0.1:8424/v3"
TEAM = os.environ.get("TDAI_TEAM_ID") or ""
USER = os.environ.get("TDAI_USER_ID") or ""
WIKI_DATA_ROOT = Path(os.environ.get("TDAI_WIKI_DATA_ROOT") or (BASE / "knowledge-data"))
KNOWLEDGE_DB = Path(os.environ.get("TDAI_KNOWLEDGE_DB") or (BASE / "knowledge.db"))


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _touch_dirs() -> None:
    for d in (STATE_DIR, JOBS_DIR, INBOX_DIR, SNAPS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def log(msg: str, path: Path = TX_LOG) -> None:
    try:
        with Path(path).open("a", encoding="utf-8") as f:
            f.write(f"{now_iso()} {msg}\n")
    except Exception:
        pass


def audit(rec: dict) -> None:
    try:
        with AUDIT_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now_iso(), **rec}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def dotenv(name: str) -> str:
    env = os.environ.get(name)
    if env:
        return env.strip()
    try:
        for line in ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return ""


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
    headers = {"Content-Type": "application/json", "x-tdai-service-id": "default"}
    if auth:
        headers["Authorization"] = "Bearer " + key()
    req = urllib.request.Request(
        KNOW + sub, data=json.dumps(body, ensure_ascii=False).encode(), headers=headers, method="POST"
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
    model = model or "glm-5.3-flash"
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
            "user-agent": "tdai-wiki-router/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = json.loads(r.read())
    if "error" in payload:
        raise RuntimeError(str(payload["error"])[:300])
    return ((payload.get("choices") or [{}])[0].get("message") or {}).get("content") or ""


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
    return re.sub(r"[\s\-_/（）()【】\[\]·、,，.。:：?!？！'\"]+", "", (s or "").lower())
