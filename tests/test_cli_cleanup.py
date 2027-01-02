"""用本地 Python 进程模拟 CLI，不探测或调用已安装的 Agent。"""
from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from synapse import acp_client


# 让后代持有输出管道并忽略 TERM。即使测试中断，夹具也会自行退出。
_STALLED_CLI = """
import os, signal, sys, time
if os.fork():
    if sys.argv[1] == "interrupt":
        time.sleep(8)
    os._exit(0)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
os.write(1, b"!")
time.sleep(8)
"""


@unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
class TestCliCleanup(unittest.TestCase):
    def _check_cleanup(self, transport: str, interrupt: bool = False) -> None:
        popen = subprocess.Popen
        killpg = os.killpg
        mode = "interrupt" if interrupt else "timeout"
        commands = {"opencode": "native", "acpx": "wrapper" if transport == "acpx" else None}
        expected = ["wrapper", "opencode", "exec", mode] if transport == "acpx" else ["native", "run", mode]

        def spawn(cmd, **kwargs):
            self.assertEqual(cmd, expected)
            self.assertTrue(kwargs.get("start_new_session"))
            proc = popen([sys.executable, "-c", _STALLED_CLI, mode], **kwargs)
            self.proc = proc
            # 等后代完成信号设置后再启动超时计时，不依赖本机 Python 启动速度。
            self.assertTrue(select.select([proc.stdout], [], [], 3)[0])
            self.assertEqual(os.read(proc.stdout.fileno(), 1), b"!")
            self.reader = os.dup(proc.stdout.fileno())
            self.addCleanup(os.close, self.reader)
            if interrupt:
                proc.communicate = mock.Mock(side_effect=KeyboardInterrupt)
            else:
                self.assertEqual(proc.wait(timeout=2), 0)
            return proc

        def signal_group(pgid, sig):
            self.assertNotEqual(pgid, os.getpgrp())
            self.assertEqual(pgid, self.proc.pid)
            killpg(pgid, sig)

        with mock.patch.object(acp_client, "which_agent", side_effect=commands.get), \
             mock.patch.object(subprocess, "Popen", side_effect=spawn), \
             mock.patch.object(os, "killpg", side_effect=signal_group) as signals:
            start = time.monotonic()
            if interrupt:
                with self.assertRaises(KeyboardInterrupt):
                    acp_client.run_cli_prompt("opencode", mode)
            else:
                result = acp_client.run_cli_prompt("opencode", mode, timeout=0.05)
                self.assertEqual(result, acp_client.ProtocolRunResult(False, transport, "", error=f"{transport}_timeout"))
            self.assertLess(time.monotonic() - start, 5)
            self.assertEqual([call.args[1] for call in signals.call_args_list], [signal.SIGTERM, signal.SIGKILL])
            self.assertIsNotNone(self.proc.returncode)
            self.assertTrue(self.proc.stdout.closed and self.proc.stderr.closed)
            # 通过管道 EOF 判定后代已退出，避免僵尸进程导致 PID 检查误判。
            self.assertTrue(select.select([self.reader], [], [], 1)[0])
            self.assertEqual(os.read(self.reader, 1), b"")

    def test_timeout_after_leader_exit(self) -> None:
        for transport in ("cli", "acpx"):
            with self.subTest(transport=transport):
                self._check_cleanup(transport)

    def test_interrupt_propagates_after_cleanup(self) -> None:
        for transport in ("cli", "acpx"):
            with self.subTest(transport=transport):
                self._check_cleanup(transport, interrupt=True)

    def test_success_preserves_output_and_session(self) -> None:
        sid = "12345678-1234-1234-1234-123456789012"
        script = f"import sys; print(' done '); print('session id: {sid}', file=sys.stderr)"
        popen = subprocess.Popen

        def spawn(cmd, **kwargs):
            return popen([sys.executable, "-c", script], **kwargs)

        for transport in ("cli", "acpx"):
            commands = {"codex": "native", "acpx": "wrapper" if transport == "acpx" else None}
            working = mock.Mock()
            with self.subTest(transport=transport), \
                 mock.patch.object(acp_client, "which_agent", side_effect=commands.get), \
                 mock.patch.object(acp_client, "_snapshot_latest_session", return_value=set()), \
                 mock.patch.object(subprocess, "Popen", side_effect=spawn), \
                 mock.patch.object(os, "killpg") as signals:
                result = acp_client.run_cli_prompt("codex", "prompt", on_working=working)
                self.assertEqual(result, acp_client.ProtocolRunResult(True, transport, "done", session_id=sid))
                working.assert_called_once_with()
                signals.assert_not_called()


class TestCliFallback(unittest.TestCase):
    def test_non_posix_keeps_subprocess_run(self) -> None:
        with mock.patch.object(acp_client, "os", name="os") as platform, \
             mock.patch.object(subprocess, "run") as run:
            platform.name = "nt"
            result = acp_client._run_cli_command(["agent"], ".", {}, 3)
            self.assertIs(result, run.return_value)
            run.assert_called_once_with(
                ["agent"], cwd=".", env={}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3,
            )
