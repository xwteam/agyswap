"""第四轮各项修正合并时补的几条回归。"""
import os

from test_agyswap import SCOPE, UNIFIED, LEGACY, S
from test_round3 import TxnBase


class DiscardWithoutPoolTest(TxnBase):
    """确认不了提交状态就保留现场和记录，不能让下一条命令接管半切换现场。"""

    def _crash_then_lose_pool(self):
        before, target = self.seed_au()
        self.crashed(before, target, **{LEGACY: None, UNIFIED: target[UNIFIED]})
        live = self.live_files()
        os.rename(self.pool_path, self.pool_path + ".moved-away")
        return live

    def test_auto_restore_and_discard_all_refuse(self):
        live = self._crash_then_lose_pool()
        r = self.run_swap("list", ok=False)
        self.assertNotIn("意外错误", r.stderr)
        self.assertEqual(self.live_files(), live)
        self.assertTrue(self.journal_exists())
        r = self.run_swap("recover", "--restore", ok=False)
        self.assertEqual(self.live_files(), live, "不知道提交没有，--restore 不能动现场")
        self.assertTrue(self.journal_exists())
        r = self.run_swap("recover", "--discard", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("找回", r.stderr)
        self.assertEqual(self.live_files(), live)
        self.assertTrue(self.journal_exists())
        self.assertFalse(os.path.exists(self.pool_path), "不替人造一个空池")
        self.assertFalse(self.leftovers("replaced-"))
