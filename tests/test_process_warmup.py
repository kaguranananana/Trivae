"""bootstrap process_warmup 回归测试：Textual 坏 stderr 下 tqdm mp lock 预热。

背景：Textual App 把 ``sys.stderr`` 替换成 ``_PrintCapture``（``fileno()`` 返回 -1），
CPython 3.14 ``resource_tracker._launch()`` 不校验 fd 值就把 -1 传给
``_posixsubprocess.fork_exec``，导致嵌入模型首次加载时 tqdm 惰性建锁抛出
``ValueError: bad value(s) in fds_to_keep``。本文件固化上游失败模式本身与
预热修复的确定性链路，不依赖 torch / sentence-transformers / 网络 / 真实模型。
"""

from __future__ import annotations

import multiprocessing
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tqdm.std import TqdmDefaultWriteLock

from trivae.bootstrap import application as application_module
from trivae.bootstrap.application import create_application
from trivae.bootstrap.process_warmup import warm_tqdm_multiprocessing_lock


class _PrintCaptureLikeStderr:
    """模拟 textual.app._PrintCapture 行为：fileno() 返回 -1 而不是抛异常。"""

    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        return None

    def fileno(self) -> int:
        return -1


@unittest.skipUnless(os.name == "posix", "tqdm multiprocessing lock 仅存在于 POSIX fork 平台")
class ProcessWarmupTests(unittest.TestCase):
    """验证 warm_tqdm_multiprocessing_lock 的修复、幂等与接线 contract。"""

    _MP_LOCK_MISSING = object()

    def setUp(self) -> None:
        # 用 spawn 复现会启动 resource tracker 的锁；Linux 默认 fork 不走这条路径。
        self.enterContext(mock.patch("multiprocessing.RLock", multiprocessing.get_context("spawn").RLock))
        # 保存并恢复 tqdm 类上的缓存锁属性：每个用例从"无缓存锁"出发，
        # 保证预热与建锁路径真实执行；其它测试也不会看到本文件创建的锁状态。
        self._original_mp_lock = getattr(TqdmDefaultWriteLock, "mp_lock", self._MP_LOCK_MISSING)
        self.addCleanup(self._restore_mp_lock)
        if hasattr(TqdmDefaultWriteLock, "mp_lock"):
            delattr(TqdmDefaultWriteLock, "mp_lock")

    def _restore_mp_lock(self) -> None:
        if self._original_mp_lock is self._MP_LOCK_MISSING:
            if hasattr(TqdmDefaultWriteLock, "mp_lock"):
                delattr(TqdmDefaultWriteLock, "mp_lock")
        else:
            TqdmDefaultWriteLock.mp_lock = self._original_mp_lock

    def test_warmup_before_broken_stderr_allows_lock_creation(self) -> None:
        """修复与幂等验证：预热发生在 stdio 冻结之前，重复调用返回同一缓存锁，随后坏 stderr 下建锁成功。"""

        warm_tqdm_multiprocessing_lock()
        warmed_lock = getattr(TqdmDefaultWriteLock, "mp_lock")
        self.assertIsNotNone(warmed_lock)
        warm_tqdm_multiprocessing_lock()
        self.assertIs(warmed_lock, getattr(TqdmDefaultWriteLock, "mp_lock"))

        with mock.patch("sys.stderr", new=_PrintCaptureLikeStderr()):
            lock = TqdmDefaultWriteLock()
            self.assertIn(TqdmDefaultWriteLock.mp_lock, lock.locks)

    def test_create_application_invokes_warmup_once(self) -> None:
        """接线：create_application 构造 Application 时恰好触发一次预热入口。

        该位置在 TrivaeChatApp.run() 替换 stdio 之前，即消除缺陷窗口的正确时点。
        """

        calls: list[int] = []

        def counting_warmup() -> None:
            calls.append(1)

        with tempfile.TemporaryDirectory() as temporary:
            database_path = Path(temporary) / "warmup-wiring.sqlite3"
            with (
                mock.patch.object(
                    application_module,
                    "warm_tqdm_multiprocessing_lock",
                    side_effect=counting_warmup,
                ),
                create_application(database_path),
            ):
                pass

        self.assertEqual(calls, [1])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
