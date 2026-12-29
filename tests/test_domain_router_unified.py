from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
sys.path.insert(0, str(ROOT / "mcp"))

import conv2wiki  # noqa: E402
import domain_autocreate  # noqa: E402
import domain_router  # noqa: E402
import semantic_index  # noqa: E402
import wlib  # noqa: E402


class DomainRouterAndFreezeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.orig_wlib = {
            "STATE_DIR": wlib.STATE_DIR,
            "JOBS_DIR": wlib.JOBS_DIR,
            "INBOX_DIR": wlib.INBOX_DIR,
            "SNAPS_DIR": wlib.SNAPS_DIR,
            "BACKUP_DIR": wlib.BACKUP_DIR,
            "TOPIC_INDEX": wlib.TOPIC_INDEX,
            "SEMANTIC_DB": wlib.SEMANTIC_DB,
            "DOMAIN_MAP": wlib.DOMAIN_MAP,
        }
        self.orig_map = domain_router.MAP_PATH

        wlib.STATE_DIR = base / "state"
        wlib.JOBS_DIR = wlib.STATE_DIR / "jobs"
        wlib.INBOX_DIR = base / "inbox"
        wlib.SNAPS_DIR = base / "snaps"
        wlib.BACKUP_DIR = base / "backups"
        wlib.TOPIC_INDEX = wlib.STATE_DIR / "topic_index.json"
        wlib.SEMANTIC_DB = wlib.STATE_DIR / "semantic_index.db"
        wlib.DOMAIN_MAP = base / "domain_map.json"
        domain_router.MAP_PATH = str(wlib.DOMAIN_MAP)

        wlib.DOMAIN_MAP.write_text(
            json.dumps(
                {
                    "infra": {
                        "wiki_id": "wiki-aaaa1111",
                        "name": "基础设施",
                        "summary": "服务器与网络",
                        "aliases": ["nginx", "docker", "端口"],
                    },
                    "finance": {
                        "wiki_id": "wiki-bbbb2222",
                        "name": "投资研究",
                        "summary": "持仓与策略",
                        "aliases": ["仓位", "基金"],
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
                    "title": "边缘网关节点",
                    "type": "entity",
                    "aliases": ["Edge 节点"],
                    "description": "端口 8443",
                }
            ],
            replace_all=True,
            use_embeddings=False,
        )

    def tearDown(self):
        for k, v in self.orig_wlib.items():
            setattr(wlib, k, v)
        domain_router.MAP_PATH = self.orig_map
        self.tmp.cleanup()

    def test_l1_unified_routing_filters_skip_and_uses_mcp_router(self):
        items = [
            {"id": "m1", "content": "刚才执行了 ls -la 排查目录权限", "created_at": "2026-12-30T00:00:01Z"},
            {"id": "m2", "content": "Edge 节点新增 8444 TLS 端口", "created_at": "2026-12-30T00:00:02Z"},
            {"id": "m3", "content": "随便聊聊今天天气不错", "created_at": "2026-12-30T00:00:03Z"},
        ]
        filter_resp = json.dumps(
            {
                "items": [
                    {"id": "m1", "decision": "skip", "title": "", "summary": "", "why": "排障流水"},
                    {"id": "m2", "decision": "keep", "title": "Edge 节点", "summary": "网关端口更新", "why": "配置事实"},
                    {"id": "m3", "decision": "keep", "title": "天气闲聊", "summary": "无归属内容", "why": "测试unsure"},
                ]
            },
            ensure_ascii=False,
        )
        with mock.patch.object(conv2wiki, "llm_chat", return_value=filter_resp), mock.patch.object(
            wlib, "llm_chat", return_value='{"domain":"unsure","confidence":0.1,"why":"无合适域"}'
        ):
            res = domain_router.route_l1_items(items, use_llm=True, use_embeddings=False, use_ks_search=False)

        self.assertEqual(res["skipped"], 1)
        self.assertIn("infra", res["routed"])
        self.assertEqual(len(res["routed"]["infra"]), 1)
        self.assertEqual(res["routed"]["infra"][0]["_route"]["how"], "alias_match")
        self.assertEqual(len(res["unsure_items"]), 1)
        self.assertEqual(res["unsure_items"][0]["id"], "m3")

    def test_autocreate_respects_freeze_domains_guard(self):
        domains = json.loads(wlib.DOMAIN_MAP.read_text(encoding="utf-8"))
        group = [
            {"id": "1", "text": "某全新主题 A"},
            {"id": "2", "text": "某全新主题 B"},
            {"id": "3", "text": "某全新主题 C"},
        ]
        llm_create = json.dumps(
            {
                "action": "create",
                "domain": "",
                "name": "全新微域",
                "summary": "测试建域",
                "aliases": ["测试"],
                "max_pages": 20,
                "why": "新主题",
            },
            ensure_ascii=False,
        )
        with mock.patch.object(conv2wiki, "llm_chat", return_value=llm_create):
            dec_frozen = domain_autocreate.judge(domains, "new-micro", group, {}, merge_only=True)
            self.assertEqual(dec_frozen["action"], "hold")
            self.assertIn("guard:domains-frozen", dec_frozen["why"])

            dec_unfrozen = domain_autocreate.judge(domains, "new-micro", group, {}, merge_only=False)
            self.assertEqual(dec_unfrozen["action"], "create")

        # 冻结模式下 merge 决策仍正常放行
        llm_merge = json.dumps(
            {"action": "merge", "domain": "infra", "name": "", "summary": "", "aliases": [], "why": "属于基础设施"},
            ensure_ascii=False,
        )
        with mock.patch.object(conv2wiki, "llm_chat", return_value=llm_merge):
            dec_merge = domain_autocreate.judge(domains, "net-extra", group, {}, merge_only=True)
            self.assertEqual(dec_merge["action"], "merge")
            self.assertEqual(dec_merge["domain"], "infra")


if __name__ == "__main__":
    unittest.main()
