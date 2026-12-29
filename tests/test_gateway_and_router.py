from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp"))

import gateway  # noqa: E402
import inbox_ops  # noqa: E402
import router  # noqa: E402
import semantic_index  # noqa: E402
import wlib  # noqa: E402


class GatewayRouterInboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.orig = {
            "STATE_DIR": wlib.STATE_DIR,
            "JOBS_DIR": wlib.JOBS_DIR,
            "INBOX_DIR": wlib.INBOX_DIR,
            "SNAPS_DIR": wlib.SNAPS_DIR,
            "BACKUP_DIR": wlib.BACKUP_DIR,
            "AUDIT_FILE": wlib.AUDIT_FILE,
            "TOPIC_INDEX": wlib.TOPIC_INDEX,
            "SEMANTIC_DB": wlib.SEMANTIC_DB,
            "DOMAIN_MAP": wlib.DOMAIN_MAP,
            "TX_LOG": wlib.TX_LOG,
            "TEAM": wlib.TEAM,
            "USER": wlib.USER,
        }
        wlib.STATE_DIR = base / "state"
        wlib.JOBS_DIR = wlib.STATE_DIR / "jobs"
        wlib.INBOX_DIR = base / "inbox"
        wlib.SNAPS_DIR = base / "snaps"
        wlib.BACKUP_DIR = base / "backups"
        wlib.AUDIT_FILE = base / "audit.jsonl"
        wlib.TOPIC_INDEX = wlib.STATE_DIR / "topic_index.json"
        wlib.SEMANTIC_DB = wlib.STATE_DIR / "semantic_index.db"
        wlib.TX_LOG = base / "tx.log"
        wlib.TEAM = "team-placeholder"
        wlib.USER = "usr-placeholder"
        wlib.DOMAIN_MAP = base / "domain_map.json"
        wlib.DOMAIN_MAP.write_text(
            json.dumps(
                {
                    "infra": {
                        "wiki_id": "wiki-aaaa1111",
                        "name": "基础设施",
                        "summary": "服务器、代理、容器与网络",
                        "aliases": ["nginx", "docker", "gateway", "端口"],
                    },
                    "finance": {
                        "wiki_id": "wiki-bbbb2222",
                        "name": "投资与研究",
                        "summary": "投资策略与持仓",
                        "aliases": ["仓位", "定投", "基金", "策略"],
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        semantic_index.upsert_entries(
            [
                {
                    "domain": "infra",
                    "path": "wiki/edge-gateway.md",
                    "title": "边缘网关 Alpha 节点",
                    "type": "entity",
                    "topic": "gateway",
                    "aliases": ["Edge GW 节点"],
                    "description": "TCP 8443 接入网关",
                },
                {
                    "domain": "finance",
                    "path": "wiki/dca-plan.md",
                    "title": "指数基金定投纪律",
                    "type": "concept",
                    "topic": "funds",
                    "aliases": ["定投原则"],
                    "description": "每周定投规则",
                },
            ],
            replace_all=True,
            use_embeddings=False,
        )

    def tearDown(self):
        for k, v in self.orig.items():
            setattr(wlib, k, v)
        self.tmp.cleanup()

    def test_router_exact_alias_and_keyword_fallback(self):
        # 1) 别名精确命中 → 不调 LLM 直接进 infra
        with mock.patch.object(wlib, "llm_chat", side_effect=AssertionError("should not call LLM")):
            r = router.route("Edge GW 节点", "更新端口配置", use_llm=True, use_embeddings=False, use_ks_search=False)
            self.assertEqual(r["domain"], "infra")
            self.assertEqual(r["how"], "alias_match")
            self.assertGreaterEqual(r["confidence"], 0.95)

        # 2) LLM 挂了且别名 >=2 → 关键词兜底
        with mock.patch.object(wlib, "llm_chat", side_effect=RuntimeError("llm down")):
            r2 = router.route(
                "新网关配置",
                "部署 docker 容器和 nginx 反代端口转发",
                use_llm=True,
                use_embeddings=False,
                use_ks_search=False,
            )
            self.assertEqual(r2["domain"], "infra")
            self.assertEqual(r2["how"], "keyword")

        # 3) 仅命中 1 个关键词且 LLM unsure → 进 inbox (domain=None)
        with mock.patch.object(wlib, "llm_chat", return_value='{"domain":"unsure","confidence":0.2,"why":"不确定"}'):
            r3 = router.route(
                "随手记",
                "今天看了一个新工具",
                use_llm=True,
                use_embeddings=False,
                use_ks_search=False,
            )
            self.assertIsNone(r3["domain"])

    def test_gateway_merge_hint_overwrite_backup_and_idempotency(self):
        written_files: list[dict] = []

        def fake_k(sub, body, auth=False, timeout=60):
            if sub == "/wiki/raw/ls":
                return {"items": [{"filename": "edge-gw-节点.md", "status": "ingested"}]}
            if sub == "/wiki/raw/read":
                return {"items": [{"content": "旧版 raw 原文"}]}
            if sub == "/wiki/raw/write":
                written_files.extend(body["files"])
                return {"ok": True}
            if sub == "/wiki/get":
                return {"status": "ready", "page_count": 10}
            return {}

        with mock.patch.object(wlib, "k", side_effect=fake_k):
            res = gateway.write_document(
                title="Edge GW 节点",
                content="新增 8444 端口与限速配置。",
                author="test-agent",
                summary="更新边缘网关端口",
                topic="gateway",
                idempotency_key="req-001",
                use_llm=False,
                use_embeddings=False,
                use_ks_search=False,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["domain"], "infra")
            self.assertTrue(res["overwritten"])
            self.assertTrue(Path(res["prev_backup"]).is_file())
            self.assertEqual(Path(res["prev_backup"]).read_text(encoding="utf-8"), "旧版 raw 原文")
            self.assertEqual(len(res["merge_hints"]), 1)
            self.assertEqual(res["merge_hints"][0]["title"], "边缘网关 Alpha 节点")
            # 检查写入的 raw 正文确实包含 Merge Hint 和 topic 提示
            raw_content = written_files[0]["content"]
            self.assertIn("[编译合并提示]", raw_content)
            self.assertIn("边缘网关 Alpha 节点", raw_content)
            self.assertIn("topic: gateway", raw_content)

            # 相同 idempotency_key 重试应直接幂等返回，不重复写
            res_dup = gateway.write_document(
                title="Edge GW 节点",
                content="新增 8444 端口与限速配置。",
                author="test-agent",
                idempotency_key="req-001",
                use_llm=False,
                use_embeddings=False,
                use_ks_search=False,
            )
            self.assertTrue(res_dup["deduplicated"])
            self.assertEqual(len(written_files), 1)

    def test_cross_domain_warning_and_inbox_lifecycle(self):
        written: list[dict] = []

        def fake_k(sub, body, auth=False, timeout=60):
            if sub == "/wiki/raw/ls":
                return {"items": []}
            if sub == "/wiki/raw/write":
                written.extend(body["files"])
                return {"ok": True}
            if sub == "/wiki/get":
                return {"status": "ready"}
            return {}

        # 显式指定 finance，但标题精确命中 infra 已有页 → 必须触发 cross_domain_warnings
        with mock.patch.object(wlib, "k", side_effect=fake_k):
            res = gateway.write_document(
                title="边缘网关 Alpha 节点",
                content="费用账单记录",
                author="test-agent",
                domain="finance",
                use_llm=False,
                use_embeddings=False,
                use_ks_search=False,
            )
            self.assertEqual(len(res["cross_domain_warnings"]), 1)
            self.assertEqual(res["cross_domain_warnings"][0]["domain"], "infra")

        # 写入 unsure → 进 inbox → 列出 → retry 仍 unsure → assign → 归档
        with mock.patch.object(wlib, "llm_chat", return_value='{"domain":"unsure","confidence":0.1,"why":"未知"}'):
            pend = gateway.write_document(
                title="临时灵感备忘",
                content="一些尚未归类的记录",
                author="test-agent",
                use_llm=True,
                use_embeddings=False,
                use_ks_search=False,
            )
            self.assertTrue(pend["pending"])
            inbox_id = pend["inbox_id"]
            self.assertEqual(len(inbox_ops.list_inbox()), 1)

            r_still = inbox_ops.resolve_inbox(
                inbox_id, "retry", use_llm=True, use_embeddings=False, use_ks_search=False
            )
            self.assertFalse(r_still["ok"])
            self.assertEqual(r_still["reason"], "still_unsure")

        with mock.patch.object(wlib, "k", side_effect=fake_k):
            r_asgn = inbox_ops.resolve_inbox(inbox_id, "assign", domain="finance", use_embeddings=False)
            self.assertTrue(r_asgn["ok"])
            self.assertEqual(len(inbox_ops.list_inbox()), 0)
            self.assertTrue(Path(r_asgn["archived"]).is_file())


if __name__ == "__main__":
    unittest.main()
