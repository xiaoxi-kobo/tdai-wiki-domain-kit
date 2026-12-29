#!/usr/bin/env python3
"""semantic_index.py — 轻量全库侧车索引（SQLite + FTS5 + 别名 + 可选增量向量）。

设计目标：
  1. 零第三方依赖（仅 Python 标准库 sqlite3 / array / math），轻松运行在 200MB 内存上限内。
  2. 三层统一召回：
     - 精确归一化标题 / aliases 命中（硬信号，100% 确定性）
     - FTS5 + CJK 二元组词法检索（离线可用，精准抓端口/域名/术语）
     - 可选 OpenAI 兼容 Embedding 余弦检索（按内容哈希增量缓存，解决跨表述同义问题；
       端点未配置或异常时自动降级，绝不阻断读写）
  3. 同步导出兼容旧版格式 `state/topic_index.json`，并支撑虚拟专题视图（views）与全局查重。

用法：
  python3 semantic_index.py rebuild [--no-embed]
  python3 semantic_index.py refresh <domain> [--no-embed]
  python3 semantic_index.py search "<query>" [--top-k 8]
  python3 semantic_index.py duplicates [--min-score 0.84]
  python3 semantic_index.py views [--domain <slug>]
"""
from __future__ import annotations

import argparse
import array
import hashlib
import json
import operator
import re
import sqlite3
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wlib

STRUCT_NAMES = wlib.STRUCT_NAMES
EMBED_BATCH_SIZE = 32


def _db_path() -> Path:
    return wlib.SEMANTIC_DB


def _connect(path: Path | None = None) -> sqlite3.Connection:
    p = path or _db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    _init_schema(con)
    return con


def _init_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS pages (
            domain TEXT NOT NULL,
            path TEXT NOT NULL,
            title TEXT NOT NULL,
            norm_title TEXT NOT NULL,
            page_type TEXT NOT NULL DEFAULT '',
            topic TEXT NOT NULL DEFAULT '',
            aliases_json TEXT NOT NULL DEFAULT '[]',
            tags_json TEXT NOT NULL DEFAULT '[]',
            description TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL DEFAULT '',
            embed_model TEXT NOT NULL DEFAULT '',
            embed_dim INTEGER NOT NULL DEFAULT 0,
            embed_blob BLOB,
            updated_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (domain, path)
        );
        CREATE INDEX IF NOT EXISTS idx_pages_norm_title ON pages(norm_title);
        CREATE INDEX IF NOT EXISTS idx_pages_domain ON pages(domain);
        CREATE INDEX IF NOT EXISTS idx_pages_topic ON pages(topic);

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    try:
        con.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
                domain UNINDEXED,
                path UNINDEXED,
                title,
                aliases,
                topic,
                tags,
                description,
                bigrams
            )
            """
        )
    except sqlite3.OperationalError:
        pass


def _tokenize_terms(text: str) -> set[str]:
    """抽取英文/数字词元 + 中文二元组，兼顾中英文精准检索与相似度计算。"""
    s = (text or "").lower()
    tokens: set[str] = set()
    for word in re.findall(r"[a-z0-9][a-z0-9._-]{1,}", s):
        tokens.add(word)
        if "-" in word or "_" in word or "." in word:
            for part in re.split(r"[-_.]+", word):
                if len(part) >= 2:
                    tokens.add(part)
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(run) == 1:
            tokens.add(run)
        else:
            for i in range(len(run) - 1):
                tokens.add(run[i: i + 2])
    return tokens


def _bigrams_text(text: str) -> str:
    return " ".join(sorted(_tokenize_terms(text)))


def _pack_vec(vec: list[float]) -> bytes:
    return array.array("f", vec).tobytes()


def _unpack_vec(blob: bytes | None) -> array.array | None:
    if not blob:
        return None
    arr = array.array("f")
    arr.frombytes(blob)
    return arr


def _dot(a: array.array | list[float] | tuple[float, ...], b: array.array | list[float] | tuple[float, ...]) -> float:
    la, lb = len(a), len(b)
    if la == 0 or lb == 0:
        return 0.0
    if la == lb:
        return float(sum(map(operator.mul, a, b)))
    n = la if la < lb else lb
    return float(sum(map(operator.mul, a[:n], b[:n])))


def _page_embed_text(entry: dict[str, Any]) -> str:
    parts = [entry.get("title") or ""]
    aliases = entry.get("aliases") or []
    if aliases:
        parts.append("别名: " + "、".join(str(a) for a in aliases[:10]))
    topic = entry.get("topic") or ""
    if topic:
        parts.append("专题: " + topic)
    tags = entry.get("tags") or []
    if tags:
        parts.append("标签: " + " ".join(str(t) for t in tags[:10]))
    desc = entry.get("description") or ""
    if desc:
        parts.append(desc[:300])
    return "\n".join(p for p in parts if p).strip()


def _content_hash(entry: dict[str, Any]) -> str:
    raw = json.dumps(
        {
            "title": entry.get("title") or "",
            "type": entry.get("type") or "",
            "topic": entry.get("topic") or "",
            "aliases": entry.get("aliases") or [],
            "tags": entry.get("tags") or [],
            "description": entry.get("description") or "",
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _extract_meta_from_content(content: str) -> dict[str, Any]:
    fm, _ = wlib.parse_frontmatter(content or "")
    aliases = fm.get("aliases")
    if isinstance(aliases, str):
        aliases = [aliases]
    elif not isinstance(aliases, list):
        aliases = []
    tags = fm.get("tags")
    if isinstance(tags, str):
        tags = [tags]
    elif not isinstance(tags, list):
        tags = []
    topic = str(fm.get("topic") or fm.get("category") or "").strip()
    return {
        "aliases": [str(a).strip() for a in aliases if str(a).strip()],
        "tags": [str(t).strip() for t in tags if str(t).strip()],
        "topic": topic,
        "title": str(fm.get("title") or "").strip(),
        "description": str(fm.get("description") or "").strip(),
        "type": str(fm.get("type") or "").strip(),
    }


def _fetch_domain_pages(slug: str, cfg: dict[str, Any], read_frontmatter: bool = True) -> list[dict[str, Any]]:
    wid = cfg["wiki_id"]
    d = wlib.k("/wiki/page/ls", {"wiki_id": wid}, timeout=30)
    items = d.get("items") or d.get("pages") or []
    base_entries: list[dict[str, Any]] = []
    for p in items:
        path = str(p.get("path") or "")
        if Path(path).name in STRUCT_NAMES:
            continue
        if p.get("type") in ("structural", "purpose", "schema"):
            continue
        base_entries.append(
            {
                "domain": slug,
                "path": path,
                "title": str(p.get("title") or Path(path).stem).strip(),
                "type": str(p.get("type") or "").strip(),
                "description": str(p.get("description") or "")[:240].strip(),
                "topic": str(p.get("topic") or "").strip(),
                "aliases": list(p.get("aliases") or []),
                "tags": list(p.get("tags") or []),
            }
        )

    if read_frontmatter and base_entries:
        by_path = {e["path"]: e for e in base_entries}
        paths = list(by_path.keys())
        for i in range(0, len(paths), 20):
            chunk = paths[i: i + 20]
            try:
                rd = wlib.k("/wiki/page/read", {"wiki_id": wid, "refs": chunk}, timeout=40)
            except Exception:
                break
            for item in rd.get("items") or []:
                if item.get("not_found"):
                    continue
                ref = item.get("ref") or item.get("path") or ""
                if ref not in by_path:
                    continue
                meta = _extract_meta_from_content(item.get("content") or "")
                ent = by_path[ref]
                if meta["aliases"]:
                    ent["aliases"] = meta["aliases"]
                if meta["tags"]:
                    ent["tags"] = meta["tags"]
                if meta["topic"]:
                    ent["topic"] = meta["topic"]
                if meta["title"] and not ent["title"]:
                    ent["title"] = meta["title"]
                if meta["description"] and not ent["description"]:
                    ent["description"] = meta["description"][:240]
                if meta["type"] and not ent["type"]:
                    ent["type"] = meta["type"]

    for ent in base_entries:
        ent["norm_title"] = wlib.norm_title(ent["title"])
        ent["content_hash"] = _content_hash(ent)
    return base_entries


def _sync_fts(con: sqlite3.Connection, domains_to_replace: list[str] | None = None) -> None:
    try:
        if domains_to_replace is None:
            con.execute("DELETE FROM pages_fts")
            rows = con.execute(
                "SELECT domain, path, title, aliases_json, topic, tags_json, description FROM pages"
            ).fetchall()
        else:
            for dom in domains_to_replace:
                con.execute("DELETE FROM pages_fts WHERE domain = ?", (dom,))
            placeholders = ",".join("?" for _ in domains_to_replace)
            rows = con.execute(
                f"SELECT domain, path, title, aliases_json, topic, tags_json, description "
                f"FROM pages WHERE domain IN ({placeholders})",
                domains_to_replace,
            ).fetchall()
        fts_rows = []
        for r in rows:
            aliases = " ".join(json.loads(r["aliases_json"] or "[]"))
            tags = " ".join(json.loads(r["tags_json"] or "[]"))
            bigrams = _bigrams_text(f"{r['title']} {aliases} {r['topic']} {tags} {r['description']}")
            fts_rows.append(
                (r["domain"], r["path"], r["title"], aliases, r["topic"], tags, r["description"], bigrams)
            )
        if fts_rows:
            con.executemany(
                "INSERT INTO pages_fts(domain, path, title, aliases, topic, tags, description, bigrams) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                fts_rows,
            )
    except sqlite3.OperationalError:
        pass


def _compute_missing_embeddings(
    con: sqlite3.Connection,
    entries: list[dict[str, Any]],
    existing: dict[tuple[str, str], dict[str, Any]],
    use_embeddings: bool,
) -> dict[tuple[str, str], tuple[str, int, bytes]]:
    """增量向量化：仅对内容哈希变化或模型变化的页面调 Embedding API。"""
    results: dict[tuple[str, str], tuple[str, int, bytes]] = {}
    cfg = wlib.embedding_config() if use_embeddings else None
    target_model = cfg["model"] if cfg else ""

    need: list[dict[str, Any]] = []
    for ent in entries:
        key = (ent["domain"], ent["path"])
        old = existing.get(key)
        if (
            old
            and old.get("embed_blob")
            and old.get("content_hash") == ent["content_hash"]
            and (not target_model or old.get("embed_model") == target_model)
        ):
            results[key] = (old["embed_model"], int(old["embed_dim"] or 0), old["embed_blob"])
        elif cfg:
            need.append(ent)

    if not cfg or not need:
        return results

    for i in range(0, len(need), EMBED_BATCH_SIZE):
        batch = need[i: i + EMBED_BATCH_SIZE]
        texts = [_page_embed_text(e) for e in batch]
        try:
            got = wlib.embed_texts(texts)
            if not got:
                break
            model_name, vecs = got
            for ent, vec in zip(batch, vecs):
                results[(ent["domain"], ent["path"])] = (model_name, len(vec), _pack_vec(vec))
        except Exception as exc:
            wlib.log(f"semantic_index embed batch failed (degrading gracefully): {type(exc).__name__}: {str(exc)[:180]}")
            break
    return results


def upsert_entries(
    entries: list[dict[str, Any]],
    *,
    replace_domains: list[str] | None = None,
    replace_all: bool = False,
    use_embeddings: bool = True,
) -> dict[str, Any]:
    """把规范化页面条目写入 SQLite 侧车，并同步导出兼容版 topic_index.json。"""
    wlib._touch_dirs()
    con = _connect()
    try:
        existing: dict[tuple[str, str], dict[str, Any]] = {}
        for r in con.execute(
            "SELECT domain, path, content_hash, embed_model, embed_dim, embed_blob FROM pages"
        ).fetchall():
            existing[(r["domain"], r["path"])] = dict(r)

        normed: list[dict[str, Any]] = []
        for raw in entries:
            ent = {
                "domain": str(raw["domain"]),
                "path": str(raw["path"]),
                "title": str(raw.get("title") or Path(str(raw["path"])).stem).strip(),
                "type": str(raw.get("type") or "").strip(),
                "topic": str(raw.get("topic") or "").strip(),
                "aliases": [str(a).strip() for a in (raw.get("aliases") or []) if str(a).strip()],
                "tags": [str(t).strip() for t in (raw.get("tags") or []) if str(t).strip()],
                "description": str(raw.get("description") or "")[:240].strip(),
            }
            ent["norm_title"] = wlib.norm_title(ent["title"])
            ent["content_hash"] = _content_hash(ent)
            normed.append(ent)

        emb_map = _compute_missing_embeddings(con, normed, existing, use_embeddings=use_embeddings)
        now = wlib.now_iso()

        with con:
            if replace_all:
                con.execute("DELETE FROM pages")
            elif replace_domains:
                for dom in replace_domains:
                    con.execute("DELETE FROM pages WHERE domain = ?", (dom,))
            for ent in normed:
                em_model, em_dim, em_blob = emb_map.get((ent["domain"], ent["path"]), ("", 0, None))
                con.execute(
                    """
                    INSERT OR REPLACE INTO pages
                    (domain, path, title, norm_title, page_type, topic, aliases_json, tags_json,
                     description, content_hash, embed_model, embed_dim, embed_blob, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ent["domain"],
                        ent["path"],
                        ent["title"],
                        ent["norm_title"],
                        ent["type"],
                        ent["topic"],
                        json.dumps(ent["aliases"], ensure_ascii=False),
                        json.dumps(ent["tags"], ensure_ascii=False),
                        ent["description"],
                        ent["content_hash"],
                        em_model,
                        em_dim,
                        em_blob,
                        now,
                    ),
                )
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('built_at', ?)", (now,))
            _sync_fts(con, None if replace_all else replace_domains)

        stats = export_topic_index_json(con)
        stats["embedded"] = con.execute("SELECT COUNT(*) FROM pages WHERE embed_blob IS NOT NULL").fetchone()[0]
        return stats
    finally:
        con.close()


def export_topic_index_json(con: sqlite3.Connection | None = None) -> dict[str, Any]:
    """导出兼容旧版 router/script 的 topic_index.json（含新增 aliases/topic/tags 字段）。"""
    own = con is None
    if own:
        con = _connect()
    try:
        rows = con.execute(
            "SELECT domain, title, path, page_type, topic, aliases_json, tags_json, description "
            "FROM pages ORDER BY domain, path"
        ).fetchall()
        built_row = con.execute("SELECT value FROM meta WHERE key = 'built_at'").fetchone()
        built_at = built_row["value"] if built_row else wlib.now_iso()
        pages = [
            {
                "domain": r["domain"],
                "title": r["title"],
                "path": r["path"],
                "type": r["page_type"],
                "topic": r["topic"],
                "aliases": json.loads(r["aliases_json"] or "[]"),
                "tags": json.loads(r["tags_json"] or "[]"),
                "description": r["description"],
            }
            for r in rows
        ]
        data = {"built_at": built_at, "pages": pages}
        wlib.TOPIC_INDEX.parent.mkdir(parents=True, exist_ok=True)
        tmp = wlib.TOPIC_INDEX.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
        tmp.replace(wlib.TOPIC_INDEX)
        return {"built_at": built_at, "pages": len(pages), "domains": len({p["domain"] for p in pages})}
    finally:
        if own and con is not None:
            con.close()


def rebuild(use_embeddings: bool = True, read_frontmatter: bool = True) -> dict[str, Any]:
    """从 KS 全量重建侧车索引与 topic_index.json。"""
    m = wlib.domains()
    with ThreadPoolExecutor(max_workers=8) as ex:
        chunks = list(ex.map(lambda kv: _fetch_domain_pages(kv[0], kv[1], read_frontmatter=read_frontmatter), m.items()))
    entries = [p for chunk in chunks for p in chunk]
    stats = upsert_entries(entries, replace_all=True, use_embeddings=use_embeddings)
    wlib.log(
        f"semantic_index rebuild: {stats['pages']} pages / {len(m)} domains / embedded={stats.get('embedded', 0)}"
    )
    return stats


def refresh_domain(slug: str, use_embeddings: bool = True, read_frontmatter: bool = True) -> dict[str, Any]:
    """编译完成后增量刷新单个域的索引条目。"""
    m = wlib.domains()
    if slug not in m:
        return {"pages": 0, "embedded": 0}
    entries = _fetch_domain_pages(slug, m[slug], read_frontmatter=read_frontmatter)
    stats = upsert_entries(entries, replace_domains=[slug], use_embeddings=use_embeddings)
    wlib.log(f"semantic_index refresh {slug}: domain_pages={len(entries)} total={stats['pages']}")
    return {"domain_pages": len(entries), **stats}


def load_pages(domain: str | None = None) -> list[dict[str, Any]]:
    """读取全部或单域页面元数据；若 SQLite 为空则自动尝试兼容读取 topic_index.json。"""
    if _db_path().is_file():
        con = _connect()
        try:
            if domain:
                rows = con.execute("SELECT * FROM pages WHERE domain = ?", (domain,)).fetchall()
            else:
                rows = con.execute("SELECT * FROM pages").fetchall()
            if rows:
                return [
                    {
                        "domain": r["domain"],
                        "path": r["path"],
                        "title": r["title"],
                        "norm_title": r["norm_title"],
                        "type": r["page_type"],
                        "topic": r["topic"],
                        "aliases": json.loads(r["aliases_json"] or "[]"),
                        "tags": json.loads(r["tags_json"] or "[]"),
                        "description": r["description"],
                        "embed_model": r["embed_model"],
                        "embed_dim": r["embed_dim"],
                        "embed_blob": r["embed_blob"],
                    }
                    for r in rows
                ]
        finally:
            con.close()

    try:
        data = json.loads(wlib.TOPIC_INDEX.read_text(encoding="utf-8"))
        pages = data.get("pages") or []
        if domain:
            pages = [p for p in pages if p.get("domain") == domain]
        for p in pages:
            p.setdefault("norm_title", wlib.norm_title(p.get("title") or ""))
            p.setdefault("aliases", [])
            p.setdefault("tags", [])
            p.setdefault("topic", "")
        return pages
    except Exception:
        return []


def _lexical_score(q_terms: set[str], page: dict[str, Any]) -> float:
    if not q_terms:
        return 0.0
    title_terms = _tokenize_terms(" ".join([page.get("title") or ""] + list(page.get("aliases") or [])))
    full_terms = title_terms | _tokenize_terms(
        f"{page.get('topic') or ''} {' '.join(page.get('tags') or [])} {page.get('description') or ''}"
    )
    if not full_terms:
        return 0.0
    title_overlap = len(q_terms & title_terms) / len(q_terms)
    full_overlap = len(q_terms & full_terms) / len(q_terms)
    return min(1.0, 0.7 * title_overlap + 0.3 * full_overlap)


def find_candidates(
    title: str,
    summary: str = "",
    content: str = "",
    *,
    top_k: int = 5,
    domain_filter: str | None = None,
    use_embeddings: bool = True,
    min_score: float = 0.18,
) -> list[dict[str, Any]]:
    """全库混合召回候选已有页（统一 [0, 1] 可比分数），供路由、防重 Merge Hint 和全局检索共用。"""
    pages = load_pages(domain=domain_filter)
    if not pages:
        return []

    nt = wlib.norm_title(title)
    query_text = " ".join(x.strip() for x in (title, summary, (content or "")[:300]) if x and x.strip())
    q_terms = _tokenize_terms(query_text)

    q_vec: list[float] | None = None
    q_model = ""
    if use_embeddings and any(p.get("embed_blob") for p in pages):
        try:
            got = wlib.embed_texts([query_text[:1500]])
            if got:
                q_model, vecs = got
                q_vec = vecs[0]
        except Exception as exc:
            wlib.log(f"semantic_index query embed failed (fallback lexical): {type(exc).__name__}: {str(exc)[:160]}")

    scored: list[dict[str, Any]] = []
    for p in pages:
        p_norm = p.get("norm_title") or wlib.norm_title(p.get("title") or "")
        stem_norm = wlib.norm_title(Path(p.get("path") or "").stem)
        alias_norms = {wlib.norm_title(a) for a in (p.get("aliases") or []) if a}

        exact_title = bool(nt and (nt == p_norm or nt == stem_norm))
        alias_hit = bool(nt and not exact_title and nt in alias_norms)
        lex = _lexical_score(q_terms, p)

        sem = 0.0
        if q_vec is not None and p.get("embed_blob"):
            if not p.get("embed_model") or p.get("embed_model") == q_model:
                p_vec = _unpack_vec(p["embed_blob"])
                if p_vec is not None:
                    sem = max(0.0, _dot(q_vec, p_vec))

        if exact_title:
            score, kind = 1.0, "exact_title"
        elif alias_hit:
            score, kind = 0.98, "alias_match"
        elif sem > 0.0:
            score = round(0.72 * sem + 0.28 * lex, 4)
            kind = "semantic" if sem >= lex else "hybrid"
        else:
            score = round(lex, 4)
            kind = "lexical"

        if score < min_score:
            continue
        scored.append(
            {
                "domain": p["domain"],
                "path": p["path"],
                "title": p["title"],
                "type": p.get("type") or "",
                "topic": p.get("topic") or "",
                "aliases": p.get("aliases") or [],
                "description": (p.get("description") or "")[:200],
                "score": round(float(score), 4),
                "match_kind": kind,
                "exact": exact_title,
                "alias_hit": alias_hit,
                "lexical_score": round(float(lex), 4),
                "semantic_score": round(float(sem), 4),
            }
        )

    scored.sort(key=lambda r: (r["exact"], r["alias_hit"], r["score"]), reverse=True)
    return scored[: max(1, int(top_k))]


def find_duplicate_pairs(
    *,
    min_similarity: float = 0.84,
    include_cross_domain: bool = True,
    domain_filter: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """全局扫描疑似重复页对（支持同域 + 跨域，综合精确标题、别名重合、向量余弦与词法 Jaccard）。"""
    pages = load_pages(domain=domain_filter)
    if len(pages) < 2:
        return []

    raw_vecs = [_unpack_vec(p.get("embed_blob")) for p in pages]
    # 预先转为 tuple 避免内层循环重复切片分配；高维向量预生成 96 维 L2 归一化粗筛前缀加速 O(N^2) 扫描
    vecs = [tuple(v) if v is not None else None for v in raw_vecs]
    short_vecs = [
        tuple(wlib.l2_normalize(list(v[:96]))) if (v is not None and len(v) >= 192) else None
        for v in vecs
    ]
    terms = [
        _tokenize_terms(f"{p.get('title') or ''} {' '.join(p.get('aliases') or [])}")
        for p in pages
    ]
    alias_sets = [
        {p.get("norm_title") or ""} | {wlib.norm_title(a) for a in (p.get("aliases") or []) if a}
        for p in pages
    ]
    mul = operator.mul
    coarse_thresh = max(0.0, min_similarity - 0.16)

    pairs: list[dict[str, Any]] = []
    n = len(pages)
    for i in range(n):
        pi = pages[i]
        vi = vecs[i]
        svi = short_vecs[i]
        em_i = pi.get("embed_model")
        norm_i = pi["norm_title"]
        al_i = alias_sets[i]
        tm_i = terms[i]
        dom_i = pi["domain"]
        for j in range(i + 1, n):
            pj = pages[j]
            cross = dom_i != pj["domain"]
            if cross and not include_cross_domain:
                continue

            reason = ""
            sim = 0.0
            if norm_i and norm_i == pj["norm_title"]:
                reason, sim = "exact_title", 1.0
            elif (al_i & alias_sets[j]) - {""}:
                reason, sim = "alias_overlap", 0.96
            else:
                vj = vecs[j]
                if vi is not None and vj is not None and em_i == pj.get("embed_model"):
                    svj = short_vecs[j]
                    if svi is not None and svj is not None:
                        if sum(map(mul, svi, svj)) >= coarse_thresh:
                            cos = sum(map(mul, vi, vj)) if len(vi) == len(vj) else _dot(vi, vj)
                            if cos >= min_similarity:
                                reason, sim = "semantic", cos
                    else:
                        cos = sum(map(mul, vi, vj)) if len(vi) == len(vj) else _dot(vi, vj)
                        if cos >= min_similarity:
                            reason, sim = "semantic", cos
                if not reason and tm_i and terms[j]:
                    inter = len(tm_i & terms[j])
                    if inter:
                        union = len(tm_i) + len(terms[j]) - inter
                        jac = inter / union if union else 0.0
                        if jac >= min_similarity:
                            reason, sim = "lexical", jac

            if reason:
                pairs.append(
                    {
                        "cross_domain": cross,
                        "reason": reason,
                        "similarity": round(float(sim), 4),
                        "a": {"domain": pi["domain"], "path": pi["path"], "title": pi["title"], "type": pi.get("type")},
                        "b": {"domain": pj["domain"], "path": pj["path"], "title": pj["title"], "type": pj.get("type")},
                    }
                )

    pairs.sort(key=lambda x: (x["cross_domain"], x["similarity"]), reverse=True)
    return pairs[:limit]


def list_views(domain: str | None = None) -> dict[str, Any]:
    """按逻辑专题（frontmatter topic，无则回落 type）聚合虚拟目录视图，用于人类浏览而无需拆物理域。"""
    pages = load_pages(domain=domain)
    dom_meta = {}
    try:
        dom_meta = wlib.domains()
    except Exception:
        pass

    by_domain: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for p in pages:
        group = (p.get("topic") or "").strip() or (p.get("type") or "general").strip() or "general"
        by_domain[p["domain"]][group].append(
            {
                "path": p["path"],
                "title": p["title"],
                "type": p.get("type") or "",
                "topic": p.get("topic") or "",
                "description": (p.get("description") or "")[:120],
            }
        )

    out_domains = []
    for slug in sorted(by_domain.keys()):
        topics = []
        for grp in sorted(by_domain[slug].keys()):
            items = sorted(by_domain[slug][grp], key=lambda x: x["title"])
            topics.append({"group": grp, "count": len(items), "pages": items})
        out_domains.append(
            {
                "domain": slug,
                "name": (dom_meta.get(slug) or {}).get("name") or slug,
                "summary": (dom_meta.get(slug) or {}).get("summary") or "",
                "total_pages": sum(t["count"] for t in topics),
                "groups": topics,
            }
        )
    return {"domains": out_domains, "total_pages": len(pages)}


def main() -> int:
    ap = argparse.ArgumentParser(description="TDAI wiki semantic sidecar index")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_reb = sub.add_parser("rebuild")
    p_reb.add_argument("--no-embed", action="store_true")
    p_reb.add_argument("--no-frontmatter", action="store_true")

    p_ref = sub.add_parser("refresh")
    p_ref.add_argument("domain")
    p_ref.add_argument("--no-embed", action="store_true")
    p_ref.add_argument("--no-frontmatter", action="store_true")

    p_s = sub.add_parser("search")
    p_s.add_argument("query")
    p_s.add_argument("--top-k", type=int, default=8)
    p_s.add_argument("--domain", default=None)
    p_s.add_argument("--no-embed", action="store_true")

    p_d = sub.add_parser("duplicates")
    p_d.add_argument("--min-score", type=float, default=0.84)
    p_d.add_argument("--domain", default=None)
    p_d.add_argument("--in-domain-only", action="store_true")

    p_v = sub.add_parser("views")
    p_v.add_argument("--domain", default=None)

    a = ap.parse_args()
    if a.cmd == "rebuild":
        res = rebuild(use_embeddings=not a.no_embed, read_frontmatter=not a.no_frontmatter)
    elif a.cmd == "refresh":
        res = refresh_domain(a.domain, use_embeddings=not a.no_embed, read_frontmatter=not a.no_frontmatter)
    elif a.cmd == "search":
        res = find_candidates(a.query, top_k=a.top_k, domain_filter=a.domain, use_embeddings=not a.no_embed)
    elif a.cmd == "duplicates":
        res = find_duplicate_pairs(
            min_similarity=a.min_score,
            include_cross_domain=not a.in_domain_only,
            domain_filter=a.domain,
        )
    else:
        res = list_views(domain=a.domain)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
