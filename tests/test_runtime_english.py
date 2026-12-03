"""Regression guard: runtime source must not contain Hangul.

User-facing runtime strings (logs, status output, scheduler reasons, CLI defaults, view
placeholders) are English. Intentional non-ASCII UTF-8 fixtures live under tests/ and are
deliberately excluded from this scan.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

RUNTIME_DIR = Path(__file__).resolve().parents[1] / "roundtable" / "scripts" / "roundtable_rt"
# Hangul Jamo, Hangul Compatibility Jamo, Hangul Syllables (built from code points to keep this file ASCII).
HANGUL_RANGES = ((0x1100, 0x11FF), (0x3130, 0x318F), (0xAC00, 0xD7A3))
HANGUL_RE = re.compile("[" + "".join(f"{chr(lo)}-{chr(hi)}" for lo, hi in HANGUL_RANGES) + "]")


class RuntimeSourceIsHangulFreeTest(unittest.TestCase):
    def test_runtime_python_has_no_hangul(self) -> None:
        files = sorted(RUNTIME_DIR.rglob("*.py"))
        self.assertTrue(files, f"no runtime sources found under {RUNTIME_DIR}")
        offenders: list[str] = []
        for path in files:
            text = path.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if HANGUL_RE.search(line):
                    offenders.append(f"{path.relative_to(RUNTIME_DIR.parents[2])}:{lineno}: {line.strip()}")
        self.assertEqual(offenders, [], "Hangul found in runtime source:\n" + "\n".join(offenders))


if __name__ == "__main__":
    unittest.main()
