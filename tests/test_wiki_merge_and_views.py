from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
sys.path.insert(0, str(ROOT / "mcp"))

import kb  # noqa: E402
import wiki_merge  # noqa: E402
import wiki_views  # noqa: E402
import wlib  # noqa: E402


class WikiMergeAndViewsTests(unittest.TestCase):
    def test_plan_single_merge_collision_and_disambiguation(self):
        target_pages = {
            "wiki/btc.md": (
                "---\ntitle: 比特币持仓策略\ntype: concept\nsources: [\"s1.md\"]\n---\n\n"
                "长期定投 BTC 并控制杠杆比例，核心底仓不轻易清仓。\n"
            ),
            "wiki/notes.md": (
                "---\ntitle: 核心交易纪律\ntype: concept\n---\n\n"
                "单笔最大回撤不得超过总资金的百分之二。\n"
            ),
        }
        source_pages = {
            "investment-crypto": {
                # 同标题冲突 → 合并段落 + 合并 sources + 不覆盖
                "wiki/btc-dup.md": (
                    "---\ntitle: 比特币持仓策略\ntype: concept\naliases: [\"BTC 仓位\"]\nsources: [\"s2.md\"]\n---\n\n"
                    "长期定投 BTC 并控制杠杆比例，核心底仓不轻易清仓。\n\n"
                    "补充规则：极端波动期将部分现货转入冷钱包隔离风险。\n"
                ),
                # 不同标题但同名路径 → 必须自动消歧，不覆盖目标 notes.md
                "wiki/notes.md": (
                    "---\ntitle: 交易所提币白名单\ntype: entity\n---\n\n"
                    "仅允许向已验证硬件钱包地址发起提币操作。\n"
                ),
                # 正常新增页
                "wiki/eth.md": (
                    "---\ntitle: 以太坊质押记录\ntype: entity\n---\n\n"
                    "质押收益按月归档统计。\n"
                ),
            }
        }

        plan = wiki_merge.plan_single_merge(
            target_slug="investment",
            target_pages=target_pages,
            source_pages_by_slug=source_pages,
            topic_map={"investment": "principles", "investment-crypto": "crypto"},
        )
        self.assertEqual(plan["stats"]["collisions_merged"], 1)
        self.assertEqual(plan["stats"]["disambiguated"], 1)
        self.assertEqual(plan["stats"]["copied"], 1)
        self.assertEqual(plan["final_count"], 4)

        writes = dict(plan["writes"])
        # 1) 碰撞页保留原段落并合并新增段落与 aliases/sources
        btc_md = writes["wiki/btc.md"]
        fm_btc, body_btc = wlib.parse_frontmatter(btc_md)
        self.assertIn("冷钱包隔离风险", body_btc)
        self.assertIn("BTC 仓位", fm_btc["aliases"])
        self.assertEqual(set(fm_btc["sources"]), {"s1.md", "s2.md"})
        self.assertEqual(fm_btc["topic"], "principles")

        # 2) 同路径异标题页被安全消歧为 crypto-notes.md，原 notes.md 完整保留
        self.assertIn("wiki/crypto-notes.md", writes)
        fm_dis, _ = wlib.parse_frontmatter(writes["wiki/crypto-notes.md"])
        self.assertEqual(fm_dis["title"], "交易所提币白名单")
        self.assertEqual(fm_dis["topic"], "crypto")
        fm_orig_notes, _ = wlib.parse_frontmatter(writes["wiki/notes.md"])
        self.assertEqual(fm_orig_notes["title"], "核心交易纪律")

    def test_reconcile_agent_bindings_paginated_and_per_agent_isolated(self):
        # 模拟 agt-1 有 25 条绑定（超单页 20 条上限），agt-2 仅应收到共享目标，不应收到 agt-1 专属私密目标
        store: dict[str, list[dict]] = {
            "agt-1": [
                {"asset_id": f"asset-{i:02d}", "asset_type": "other", "created_by": "usr-1"}
                for i in range(23)
            ]
            + [
                {"asset_id": "wiki-old-a", "asset_type": "llm_wiki", "created_by": "usr-1"},
                {"asset_id": "wiki-old-b", "asset_type": "llm_wiki", "created_by": "usr-1"},
            ],
            "agt-2": [
                {"asset_id": "wiki-old-a", "asset_type": "llm_wiki", "created_by": "usr-1"},
            ],
        }
        calls: list[tuple[str, dict]] = []

        def fake_list(ag):
            return list(store[ag])

        def fake_meta(path, body, timeout=30):
            calls.append((path, body))
            if path == "/v3/meta/agent-fixed-asset/set":
                store[body["agent_id"]] = list(body["bindings"])
                return {"ok": True}
            return {}

        with mock.patch.object(kb, "_list_bindings", side_effect=fake_list), mock.patch.object(
            kb, "meta_call", side_effect=fake_meta
        ):
            rep = wiki_merge.reconcile_agent_bindings(
                ["agt-1", "agt-2"],
                ensure_bound_by_agent={
                    "agt-1": {"wiki-target", "wiki-private"},
                    "agt-2": {"wiki-target"},
                },
                retire_wids={"wiki-old-a", "wiki-old-b"},
                user_id="usr-1",
            )

        self.assertEqual(rep["agt-1"]["before"], 25)
        self.assertEqual(set(rep["agt-1"]["added"]), {"wiki-target", "wiki-private"})
        self.assertEqual(set(rep["agt-1"]["removed"]), {"wiki-old-a", "wiki-old-b"})
        self.assertEqual(rep["agt-1"]["after"], 25)
        # agt-2 绝不越权拿到 wiki-private
        agt2_ids = {i["asset_id"] for i in store["agt-2"]}
        self.assertEqual(agt2_ids, {"wiki-target"})

    def test_render_grouped_index_with_and_without_topics(self):
        pages = [
            {"path": "wiki/a.md", "title": "BTC 策略", "type": "concept", "topic": "crypto", "description": "现货风控"},
            {"path": "wiki/b.md", "title": "沪深300定投", "type": "concept", "topic": "funds", "description": "指数定投"},
            {"path": "wiki/index.md", "title": "Index", "type": "structural", "topic": ""},
        ]
        md = wiki_views.render_grouped_index(
            pages, domain_name="投资与持仓", topic_labels={"crypto": "加密资产", "funds": "基金持仓"}
        )
        self.assertIn("# 投资与持仓 · Index", md)
        self.assertIn("## 加密资产", md)
        self.assertIn("## 基金持仓", md)
        self.assertIn("[BTC 策略](/wiki/a.md)", md)
        self.assertNotIn("index.md", md)

        # 无 topic 时回落按 type 分组
        plain = [{"path": "wiki/e1.md", "title": "网关节点", "type": "entity", "topic": "", "description": "主力节点"}]
        md2 = wiki_views.render_grouped_index(plain)
        self.assertIn("## Entities", md2)
        self.assertIn("[网关节点](/wiki/e1.md)", md2)


if __name__ == "__main__":
    unittest.main()
