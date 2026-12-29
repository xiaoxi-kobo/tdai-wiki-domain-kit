from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
sys.path.insert(0, str(ROOT / "mcp"))

import wiki_gc  # noqa: E402
import wlib  # noqa: E402
import xworker  # noqa: E402


class WikiGcAndXworkerTests(unittest.TestCase):
    def test_gc_merge_bodies_preserves_aliases_and_sources(self):
        p1 = (
            "---\ntitle: AI 交易代理执行模式\ntype: concept\nsources: [\"raw-1.md\"]\n---\n\n"
            "正文第一段说明了主执行链路的鉴权方式与风控上限。\n"
        )
        p2 = (
            "---\ntitle: AI 代客操盘授权模式\ntype: concept\nsources: [\"raw-2.md\"]\n---\n\n"
            "正文第一段说明了主执行链路的鉴权方式与风控上限。\n\n"
            "补充说明：所有大额订单需经过二次审批后方可执行。\n"
        )
        merged = wiki_gc.merge_bodies([p1, p2], extra_aliases=["AI 代客操盘授权模式"])
        fm, body = wlib.parse_frontmatter(merged)
        self.assertIn("AI 代客操盘授权模式", fm.get("aliases") or [])
        self.assertEqual(set(fm.get("sources") or []), {"raw-1.md", "raw-2.md"})
        self.assertIn("二次审批", body)
        self.assertEqual(body.count("主执行链路的鉴权方式"), 1)

    def test_xworker_qa_detects_no_effect_and_good_diff(self):
        before = {
            "wiki/existing.md": (
                "---\ntitle: 既有页面\ntype: entity\nkind: service\nsources: [\"r0.md\"]\n---\n\n"
                + ("这是已有内容段落。" * 30)
            )
        }
        # 1) 无变化且未引用 pending raw → no_effect=True（硬失败触发回滚）
        qa_none = xworker.qa_after(before, dict(before), ["new-raw.md"])
        self.assertTrue(qa_none["no_effect"])
        self.assertEqual(qa_none["raw_not_referenced"], ["new-raw.md"])

        # 2) 新增规范页面且引用 pending raw → no_effect=False, warnings=[]
        after = dict(before)
        after["wiki/new-page.md"] = (
            "---\ntitle: 新服务节点\ntype: entity\nkind: server\nsources: [\"new-raw.md\"]\n---\n\n"
            + ("记录节点端口与部署结构，关联 [[既有页面]]。" * 15)
        )
        qa_ok = xworker.qa_after(before, after, ["new-raw.md"])
        self.assertFalse(qa_ok["no_effect"])
        self.assertEqual(qa_ok["n_added"], 1)
        self.assertEqual(qa_ok["raw_referenced"], ["new-raw.md"])
        self.assertEqual(qa_ok["warnings"], [])


if __name__ == "__main__":
    unittest.main()
