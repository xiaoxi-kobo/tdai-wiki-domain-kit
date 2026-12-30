from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def _has_fastmcp() -> bool:
    # 避免仓库根目录下的本地 mcp/ 目录遮蔽第三方 pip 包 `mcp`
    saved = list(sys.path)
    try:
        sys.path = [p for p in sys.path if Path(p or ".").resolve() != ROOT.resolve()]
        import mcp.server.fastmcp  # noqa: F401
        return True
    except Exception:
        return False
    finally:
        sys.path = saved


HAS_MCP = _has_fastmcp()


def _load_server_module():
    saved = list(sys.path)
    try:
        sys.path = [str(ROOT / "mcp")] + [p for p in sys.path if Path(p or ".").resolve() != ROOT.resolve()]
        spec = importlib.util.spec_from_file_location("tdai_mcp_server_mod", ROOT / "mcp" / "server.py")
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path = saved


@unittest.skipUnless(HAS_MCP, "mcp (FastMCP) package not installed in this environment")
class McpServerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        if str(ROOT / "mcp") not in sys.path:
            sys.path.insert(0, str(ROOT / "mcp"))
        import semantic_index
        import wlib

        server = _load_server_module()

        self.wlib = wlib
        self.server = server
        self.semantic_index = semantic_index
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
        wlib.TEAM = "team-placeholder"
        wlib.USER = "usr-placeholder"
        wlib.DOMAIN_MAP = base / "domain_map.json"
        wlib.DOMAIN_MAP.write_text(
            json.dumps(
                {
                    "infra": {"wiki_id": "wiki-aaaa1111", "name": "基础设施", "summary": "服务器与网络", "aliases": ["nginx", "docker"]},
                    "finance": {"wiki_id": "wiki-bbbb2222", "name": "投资研究", "summary": "策略与持仓", "aliases": ["仓位", "基金"]},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        semantic_index.upsert_entries(
            [
                {
                    "domain": "infra",
                    "path": "wiki/gw.md",
                    "title": "边缘网关节点",
                    "type": "entity",
                    "topic": "gateway",
                    "aliases": ["Edge GW"],
                    "description": "端口 8443 接入节点",
                }
            ],
            replace_all=True,
            use_embeddings=False,
        )

    def tearDown(self):
        for k, v in self.orig.items():
            setattr(self.wlib, k, v)
        self.tmp.cleanup()

    def test_tools_views_hybrid_search_and_inbox_resolve(self):
        self.assertTrue(self.server.mcp.settings.stateless_http)
        views = json.loads(self.server.wiki_views())
        self.assertEqual(views["total_pages"], 1)
        self.assertEqual(views["domains"][0]["groups"][0]["group"], "gateway")

        # 混合搜索在 KS BM25 返回高原始分（如 12.0）时，精确/别名匹配（0.98）仍应排第一
        def fake_search(sub, body, auth=False, timeout=60):
            if body.get("wiki_id") == "wiki-bbbb2222":
                return {
                    "results": [
                        {"path": "wiki/noise.md", "title": "无关高BM25页", "snippet": "边缘词命中", "score": 12.5, "type": "concept"}
                    ]
                }
            return {"results": []}

        with mock.patch.object(self.wlib, "k", side_effect=fake_search):
            res = json.loads(self.server.wiki_search("Edge GW", mode="hybrid"))
            self.assertEqual(len(res), 2)
            self.assertEqual(res[0]["domain"], "infra")
            self.assertEqual(res[0]["hits"][0]["path"], "wiki/gw.md")
            self.assertLessEqual(res[1]["hits"][0]["score"], 0.88)

        # 写 unsure 进 inbox，再通过 wiki_inbox_resolve 指派落域
        with mock.patch.object(self.wlib, "llm_chat", return_value='{"domain":"unsure","confidence":0.1,"why":"不确定"}'), \
                mock.patch.object(self.wlib, "k", return_value={"results": []}):
            w_res = json.loads(self.server.wiki_write(title="未归类笔记", content="正文内容", author="mcp-test"))
            self.assertTrue(w_res["pending"])
            inbox_id = w_res["inbox_id"]

        def fake_k(sub, body, auth=False, timeout=60):
            if sub == "/wiki/raw/ls":
                return {"items": []}
            if sub == "/wiki/raw/write":
                return {"ok": True}
            if sub == "/wiki/get":
                return {"status": "ready"}
            return {}

        with mock.patch.object(self.wlib, "k", side_effect=fake_k):
            r_res = json.loads(self.server.wiki_inbox_resolve(inbox_id, action="assign", domain="finance"))
            self.assertTrue(r_res["ok"])
            self.assertEqual(r_res["write"]["domain"], "finance")


if __name__ == "__main__":
    unittest.main()
