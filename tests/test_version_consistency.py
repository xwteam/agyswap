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
        if len(found) != 1:
            raise RuntimeError(f"agyswap.py 里的 VERSION 行应该恰好一处，实际 {len(found)} 处")
        cls.version = found[0]

    def test_every_readme_badge_matches_the_program_version(self):
        for rel in READMES:
            with self.subTest(readme=rel):
                badges = re.findall(r"badge/version-v([0-9]+\.[0-9]+\.[0-9]+)-", read(rel))
                self.assertEqual(badges, [self.version], f"{rel} 的版本徽章要恰好一处，且等于 agyswap.py 的 VERSION")

    def test_every_readme_lists_the_version_in_recent_updates(self):
        for rel in READMES:
            with self.subTest(readme=rel):
                # 「最近更新」表的每一行是「| 日期 | vX.Y.Z - 说明 |」，最新的在最上面
                versions = re.findall(r"(?m)^\|[^|\n]*\|\s*v([0-9]+\.[0-9]+\.[0-9]+)\b", read(rel))
                self.assertTrue(versions, f"{rel} 里没找到「最近更新」表")
                self.assertEqual(versions[0], self.version, f"{rel} 的「最近更新」表第一行应该是 v{self.version}")

    def test_changelog_newest_section_is_the_version(self):
        sections = re.findall(r"(?m)^## \[([0-9]+\.[0-9]+\.[0-9]+)\] - \d{4}-\d{2}-\d{2}$", read("CHANGELOG.md"))
        self.assertTrue(sections, "CHANGELOG.md 里没有「## [X.Y.Z] - 日期」这样的小节")
        self.assertEqual(sections[0], self.version, "CHANGELOG.md 最上面那个版本小节应该是当前版本")


if __name__ == "__main__":
    unittest.main()
