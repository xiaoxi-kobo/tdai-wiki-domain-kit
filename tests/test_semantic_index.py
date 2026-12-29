from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp"))

import semantic_index  # noqa: E402
import wlib  # noqa: E402


class SemanticIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.orig = {
            "STATE_DIR": wlib.STATE_DIR,
            "JOBS_DIR": wlib.JOBS_DIR,
            "INBOX_DIR": wlib.INBOX_DIR,
            "SNAPS_DIR": wlib.SNAPS_DIR,
            "BACKUP_DIR": wlib.BACKUP_DIR,
            "TOPIC_INDEX": wlib.TOPIC_INDEX,
            "SEMANTIC_DB": wlib.SEMANTIC_DB,
            "DOMAIN_MAP": wlib.DOMAIN_MAP,
            "TX_LOG": wlib.TX_LOG,
        }
        wlib.STATE_DIR = base / "state"
        wlib.JOBS_DIR = wlib.STATE_DIR / "jobs"
        wlib.INBOX_DIR = base / "inbox"
        wlib.SNAPS_DIR = base / "snaps"
        wlib.BACKUP_DIR = base / "backups"
        wlib.TOPIC_INDEX = wlib.STATE_DIR / "topic_index.json"
        wlib.SEMANTIC_DB = wlib.STATE_DIR / "semantic_index.db"
        wlib.TX_LOG = base / "tx.log"
        wlib.DOMAIN_MAP = base / "domain_map.json"
        wlib.DOMAIN_MAP.write_text(
            json.dumps(
                {
                    "infra": {"wiki_id": "wiki-aaaa1111", "name": "基础设施", "summary": "服务器、代理、容器与网络"},
                    "finance": {"wiki_id": "wiki-bbbb2222", "name": "投资研究", "summary": "策略、标的与仓位"},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def tearDown(self):
        for k, v in self.orig.items():
            setattr(wlib, k, v)
        self.tmp.cleanup()

    def test_frontmatter_roundtrip_and_upsert(self):
        md = "---\ntitle: Edge Gateway Alpha\naliases: [\"gw-alpha\"]\nlocked: true\n---\n\nHello body.\n"
        updated = wlib.upsert_frontmatter(
            md,
            {"topic": "gateway", "aliases": ["GW-Alpha", "边缘网关 A"], "sources": ["raw-a.md"]},
            remove_keys={"locked"},
        )
        fm, body = wlib.parse_frontmatter(updated)
        self.assertEqual(fm["title"], "Edge Gateway Alpha")
        self.assertEqual(fm["topic"], "gateway")
        self.assertNotIn("locked", fm)
        self.assertEqual(fm["aliases"], ["gw-alpha", "边缘网关 A"])
        self.assertEqual(fm["sources"], ["raw-a.md"])
        self.assertIn("Hello body.", body)

    def test_exact_alias_lexical_and_views(self):
        entries = [
            {
                "domain": "infra",
                "path": "wiki/edge-gateway.md",
                "title": "边缘网关 Alpha 部署",
                "type": "entity",
                "topic": "gateway",
                "aliases": ["Edge GW Alpha", "边缘节点 A"],
                "tags": ["gateway", "tls"],
                "description": "TCP 8443 端口部署与限流参数",
            },
            {
                "domain": "finance",
                "path": "wiki/ai-trade-agent.md",
                "title": "AI 交易代理执行模式",
                "type": "concept",
                "topic": "strategy",
                "aliases": ["AI 代客操盘授权模式"],
                "tags": ["trading"],
                "description": "自动化风控与下单审批机制",
            },
        ]
        stats = semantic_index.upsert_entries(entries, replace_all=True, use_embeddings=False)
        self.assertEqual(stats["pages"], 2)
        self.assertTrue(wlib.TOPIC_INDEX.is_file())

        # 精确标题命中
        c1 = semantic_index.find_candidates("边缘网关 Alpha 部署", use_embeddings=False)
        self.assertEqual(c1[0]["match_kind"], "exact_title")
        self.assertEqual(c1[0]["domain"], "infra")

        # 别名硬命中（字面差异很大也能精确命中）
        c2 = semantic_index.find_candidates("AI 代客操盘授权模式", use_embeddings=False)
        self.assertEqual(c2[0]["match_kind"], "alias_match")
        self.assertEqual(c2[0]["domain"], "finance")
        self.assertEqual(c2[0]["path"], "wiki/ai-trade-agent.md")

        # CJK + 英文词法召回
        c3 = semantic_index.find_candidates("TCP 8443 网关部署", use_embeddings=False)
        self.assertEqual(c3[0]["path"], "wiki/edge-gateway.md")

        # 逻辑视图按 topic 分组
        views = semantic_index.list_views()
        self.assertEqual(views["total_pages"], 2)
        by_dom = {d["domain"]: d for d in views["domains"]}
        self.assertEqual(by_dom["infra"]["groups"][0]["group"], "gateway")
        self.assertEqual(by_dom["finance"]["groups"][0]["group"], "strategy")

    def test_incremental_embedding_cache_and_semantic_dedup(self):
        fake_cfg = {
            "base_url": "http://mock-embed/v1",
            "api_key": "test-key",
            "model": "mock-embed-v1",
            "request_dimensions": 4,
            "store_dim": 4,
            "send_dimensions": False,
        }
        calls: list[list[str]] = []

        def fake_embed(texts, timeout=30):
            calls.append(list(texts))
            vecs = []
            for t in texts:
                if "交易" in t or "操盘" in t:
                    vecs.append(wlib.l2_normalize([0.98, 0.15, 0.0, 0.0]))
                else:
                    vecs.append(wlib.l2_normalize([0.0, 0.0, 0.99, 0.1]))
            return "mock-embed-v1", vecs

        entries = [
            {
                "domain": "finance",
                "path": "wiki/a.md",
                "title": "AI 交易代理",
                "type": "concept",
                "description": "交易风控",
            },
            {
                "domain": "infra",
                "path": "wiki/b.md",
                "title": "Nginx 反向代理",
                "type": "entity",
                "description": "网关转发",
            },
            {
                "domain": "infra",
                "path": "wiki/c.md",
                "title": "AI 操盘执行架构",
                "type": "concept",
                "description": "自动化操盘",
            },
        ]

        with mock.patch.object(wlib, "embedding_config", return_value=fake_cfg), mock.patch.object(
            wlib, "embed_texts", side_effect=fake_embed
        ):
            st1 = semantic_index.upsert_entries(entries, replace_all=True, use_embeddings=True)
            self.assertEqual(st1["embedded"], 3)
            self.assertEqual(len(calls), 1)

            # 第二次相同内容写入：应 100% 命中缓存，0 次新 embedding 请求
            st2 = semantic_index.upsert_entries(entries, replace_all=True, use_embeddings=True)
            self.assertEqual(st2["embedded"], 3)
            self.assertEqual(len(calls), 1)

            # 语义召回跨词查询
            cands = semantic_index.find_candidates("自动操盘策略", use_embeddings=True)
            self.assertGreater(cands[0]["semantic_score"], 0.9)
            self.assertIn(cands[0]["path"], ("wiki/a.md", "wiki/c.md"))

            # 跨域语义查重发现 finance/a.md ≈ infra/c.md
            pairs = semantic_index.find_duplicate_pairs(min_similarity=0.90, include_cross_domain=True)
            self.assertEqual(len(pairs), 1)
            self.assertTrue(pairs[0]["cross_domain"])
            self.assertEqual(pairs[0]["reason"], "semantic")

    def test_embedding_failure_degrades_gracefully(self):
        fake_cfg = {
            "base_url": "http://mock-embed/v1",
            "api_key": "test-key",
            "model": "mock-embed-v1",
            "request_dimensions": 4,
            "store_dim": 4,
            "send_dimensions": False,
        }
        entries = [{"domain": "infra", "path": "wiki/x.md", "title": "Redis 集群配置", "type": "entity"}]
        with mock.patch.object(wlib, "embedding_config", return_value=fake_cfg), mock.patch.object(
            wlib, "embed_texts", side_effect=TimeoutError("upstream timeout")
        ):
            st = semantic_index.upsert_entries(entries, replace_all=True, use_embeddings=True)
            self.assertEqual(st["pages"], 1)
            self.assertEqual(st["embedded"], 0)
            hits = semantic_index.find_candidates("Redis 集群配置", use_embeddings=True)
            self.assertEqual(hits[0]["match_kind"], "exact_title")


if __name__ == "__main__":
    unittest.main()
