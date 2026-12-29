from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 严禁出现在仓库任何文件中的真实凭据、真实租户/用户/代理/Wiki ID、私钥及非本地 IP
FORBIDDEN_PATTERNS = [
    ("OpenAI/TDAI API key", re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")),
    ("GitHub PAT", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("Private Key Header", re.compile(r"BEGIN [A-Z ]*PRIVATE KEY")),
    ("Real team_id", re.compile(r"(?<![A-Za-z0-9-])team-(?!xxxx|yyyy|placeholder)[a-z0-9]{8,}\b")),
    ("Real user_id", re.compile(r"(?<![A-Za-z0-9-])usr-(?!xxxx|yyyy|placeholder)[a-z0-9]{8,}\b")),
    ("Real agent_id", re.compile(r"(?<![A-Za-z0-9-])agt-(?!xxxx|yyyy|placeholder)[a-z0-9]{8,}\b")),
    ("Real wiki_id", re.compile(r"(?<![A-Za-z0-9-])wiki-(?!xxxx|yyyy|aaaa|bbbb|target|old-)[a-z0-9]{8,}\b")),
    ("Hardcoded user home path", re.compile(r"/home/[a-z0-9_-]+/|/Users/[A-Za-z0-9_-]+/")),
    ("Non-loopback IPv4", re.compile(r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}\b")),
]

SCAN_SUFFIXES = {".py", ".md", ".json", ".env", ".txt", ".sh", ".yaml", ".yml", ".toml"}


class SecretLeakAuditTests(unittest.TestCase):
    def test_no_secrets_or_private_identifiers_in_repo(self):
        # 优先扫描 git 跟踪和未忽略文件；回退到目录遍历
        files: list[Path] = []
        try:
            out = subprocess.check_output(
                ["git", "-C", str(ROOT), "ls-files", "--cached", "--others", "--exclude-standard"],
                text=True,
            )
            files = [ROOT / line.strip() for line in out.splitlines() if line.strip()]
        except Exception:
            files = [p for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts]

        findings: list[str] = []
        this_file = Path(__file__).resolve()
        for path in files:
            if not path.is_file() or path.resolve() == this_file:
                continue
            if path.suffix.lower() not in SCAN_SUFFIXES and path.name not in (".gitignore", "LICENSE"):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            rel = path.relative_to(ROOT)
            for label, pat in FORBIDDEN_PATTERNS:
                for m in pat.finditer(text):
                    line_no = text.count("\n", 0, m.start()) + 1
                    findings.append(f"{rel}:{line_no} [{label}] matched '{m.group(0)}'")

        self.assertEqual(findings, [], "发现疑似敏感信息或真实部署标识泄露：\n" + "\n".join(findings))


if __name__ == "__main__":
    unittest.main()
