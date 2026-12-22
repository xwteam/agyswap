"""版本号要在所有该写的地方对得上：agyswap.py 的 VERSION、六份 README 的徽章和「最近更新」表、更新日志。

发新版本时这几处要一起改；漏了哪一处，这里会直接指出来。只读，不改任何文件。
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
READMES = ("README.md",) + tuple(f"docs/{lang}/README.md" for lang in ("zh-CN", "zh-TW", "en", "ja", "ko"))


def read(rel: str) -> str:
    with open(os.path.join(ROOT, *rel.split("/")), encoding="utf-8") as f:
        return f.read()


class VersionConsistencyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        found = re.findall(r'^VERSION = "([0-9]+\.[0-9]+\.[0-9]+)"$', read("agyswap.py"), flags=re.M)
        assert len(found) == 1, f"agyswap.py 里的 VERSION 行应该恰好一处，实际 {len(found)} 处"
        cls.version = found[0]

    def test_every_readme_badge_matches_the_program_version(self):
        for rel in READMES:
            with self.subTest(readme=rel):
                badges = re.findall(r"badge/version-v([0-9]+\.[0-9]+\.[0-9]+)-", read(rel))
                self.assertEqual(badges, [self.version], f"{rel} 的版本徽章要恰好一处，且等于 agyswap.py 的 VERSION")

    def test_every_readme_lists_the_version_in_recent_updates(self):
        for rel in READMES:
            with self.subTest(readme=rel):
                rows = [ln for ln in read(rel).splitlines() if ln.startswith("|") and f"v{self.version} " in ln]
                self.assertTrue(rows, f"{rel} 的「最近更新」表里没有 v{self.version} 这一行")

    def test_changelog_has_a_section_for_the_version(self):
        self.assertRegex(read("CHANGELOG.md"), rf"(?m)^## \[{re.escape(self.version)}\] - \d{{4}}-\d{{2}}-\d{{2}}$")


if __name__ == "__main__":
    unittest.main()
