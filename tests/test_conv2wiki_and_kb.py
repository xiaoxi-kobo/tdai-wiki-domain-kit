import argparse
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipeline"))

import conv2wiki  # noqa: E402
import kb  # noqa: E402


class TestConv2WikiAndKB(unittest.TestCase):
    def test_fetch_l1_reverse_pagination_and_limit(self):
        # /v2/atomic/query returns newest first; simulate 120 newer + 30 older items
        all_items = [
            {"id": f"m_{i:03d}", "created_at": f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z"}
            for i in range(150, 0, -1)
        ]

        def fake_core_call(path, body):
            self.assertEqual(path, "/v2/atomic/query")
            off = body["offset"]
            lim = body["limit"]
            return {"items": all_items[off:off + lim]}

        with mock.patch.object(conv2wiki, "core_call", side_effect=fake_core_call):
            got = conv2wiki.fetch_l1("agt-demo", "usr-demo", "team-demo", since="2026-01-01T00:00:30Z", limit=10)

        self.assertEqual(len(got), 10)
        # Earliest 10 strictly after 00:00:30Z are 00:00:31Z .. 00:00:40Z (m_031 .. m_040)
        self.assertEqual(got[0]["id"], "m_031")
        self.assertEqual(got[-1]["id"], "m_040")

    def test_kb_cmd_list_handles_null_page_count(self):
        fake_resp = {
            "items": [
                {"wiki_id": "wiki-demo-1", "status": "draft", "page_count": None, "name": "Draft Wiki"},
                {"wiki_id": "wiki-demo-2", "status": "ready", "page_count": 12, "name": "Ready Wiki"},
            ]
        }
        buf = io.StringIO()
        with mock.patch.object(kb, "call", return_value=fake_resp), redirect_stdout(buf):
            kb.cmd_list(argparse.Namespace(team="team-demo"))
        out = buf.getvalue()
        self.assertIn("wiki-demo-1", out)
        self.assertIn("pages=0", out)
        self.assertIn("wiki-demo-2", out)
        self.assertIn("pages=12", out)


if __name__ == "__main__":
    unittest.main()
