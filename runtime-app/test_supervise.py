"""Real FFmpeg process-group cancellation, through application-owned lease/shutdown cleanup."""
import asyncio
import os
import unittest
import tempfile
from pathlib import Path
import sys
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from supervise import execute_process
from livepeer_tool_ffmpeg.supervise import run
from livepeer_live_runner.sessions import Result, Sessions

class SupervisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_uses_regional_deadline_and_inherits_only_required_environment(self):
        config = {
            "LIVEPEER_TOOL_SCRATCH_SLOTS": "2", "REGIONAL_BACKEND_TIMEOUT": "480", "UNRELATED_CONFIG": "omitted",
        }
        with patch.dict(os.environ, config), \
             patch("supervise.run", AsyncMock(return_value=(0, b"{}"))) as run_worker:
            for name, timeout in (("ffmpeg-retime", 480), ("ffmpeg-masked-composite", 480), ("ffmpeg-trim", 30)):
                status, _ = await execute_process("worker.py", 30, SimpleNamespace(name=name), {}, "/tmp", {}, Mock())
                self.assertEqual(status, 200)
                self.assertEqual(run_worker.await_args.args[2], timeout)
                child_env = run_worker.await_args.args[3]
                self.assertEqual(child_env["LIVEPEER_TOOL_SCRATCH_SLOTS"], "2")
                self.assertNotIn("UNRELATED_CONFIG", child_env)

    async def test_timeout_cleanup_survives_lease_cancellation(self):
        terminated, finish_wait = asyncio.Event(), asyncio.Event()
        process = SimpleNamespace(pid=123, returncode=None)
        async def communicate(stdin):
            await asyncio.Event().wait()
        async def wait():
            await finish_wait.wait()
            process.returncode = 0
        process.communicate, process.wait = communicate, wait
        signals = []
        def killpg(pid, sig):
            self.assertEqual(pid, process.pid)
            signals.append(sig)
            if sig == signal.SIGTERM:
                terminated.set()
        with patch("livepeer_tool_ffmpeg.supervise.asyncio.create_subprocess_exec", AsyncMock(return_value=process)), \
             patch("livepeer_tool_ffmpeg.supervise.os.killpg", side_effect=killpg), \
             patch("livepeer_tool_ffmpeg.supervise.os.waitpid", side_effect=ChildProcessError) as reap:
            execution = asyncio.create_task(run(["worker"], b"", .01))
            await asyncio.wait_for(terminated.wait(), 1)
            for _ in range(2):
                execution.cancel()
                await asyncio.sleep(0)
            self.assertFalse(execution.done())
            finish_wait.set()
            with self.assertRaises(asyncio.CancelledError):
                await execution
            self.assertEqual(signals, [signal.SIGTERM, signal.SIGKILL])
            reap.assert_called_once_with(-process.pid, os.WNOHANG)

    async def test_cancellation_during_spawn_still_cleans_up_the_process(self):
        spawning, allow_spawn = asyncio.Event(), asyncio.Event()
        process = SimpleNamespace(pid=123, returncode=0, wait=AsyncMock())

        async def spawn(*args, **kwargs):
            spawning.set()
            await allow_spawn.wait()
            return process

        with patch("livepeer_tool_ffmpeg.supervise.asyncio.create_subprocess_exec", spawn), \
             patch("livepeer_tool_ffmpeg.supervise.os.killpg") as kill, \
             patch("livepeer_tool_ffmpeg.supervise.os.waitpid", side_effect=ChildProcessError):
            execution = asyncio.create_task(run(["worker"], b"", 10))
            await asyncio.wait_for(spawning.wait(), 1)
            execution.cancel()
            await asyncio.sleep(0)
            self.assertFalse(execution.done())
            allow_spawn.set()
            with self.assertRaises(asyncio.CancelledError):
                await execution
            kill.assert_called_once_with(process.pid, signal.SIGKILL)
            process.wait.assert_awaited_once()

    async def test_session_release_reaps_real_ffmpeg(self):
        await self.check_cleanup(leader_exits=False)

    async def test_exited_worker_reaps_real_ffmpeg(self):
        await self.check_cleanup(leader_exits=True)

    async def check_cleanup(self, *, leader_exits):
        pid = asyncio.get_running_loop().create_future()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        pid_file = Path(folder.name) / 'media.pid'
        program = "import subprocess,sys; p=subprocess.Popen(['ffmpeg','-v','error','-re','-f','lavfi','-i','testsrc=size=160x96:rate=24','-t','60','-f','null','-'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);open(sys.argv[1],'w').write(str(p.pid));"
        program += "sys.exit(7)" if leader_exits else "p.wait()"
        class WorkerJob:
            async def run(self, payload, report_progress):
                code, _ = await run(
                    [sys.executable, "-c", program, str(pid_file)], b"", 120,
                    started=pid.set_result,
                )
                return Result(502 if code else 200, {})

            async def cancel(self):
                pass

        sessions = Sessions(60, lambda sid, name: WorkerJob(), capacity=1)
        self.addAsyncCleanup(sessions.close)
        sessions.reserve("session", "ffmpeg-trim", lambda: "tool")
        job = sessions.jobs["session"]
        sessions.submit(job, {})
        child = await asyncio.wait_for(pid, 3)
        for _ in range(100):
            if pid_file.exists():
                break
            await asyncio.sleep(.01)
        media = int(pid_file.read_text())
        if leader_exits:
            await asyncio.wait_for(job.execution, 3)
            self.assertEqual(job.result.status, 502)
        else:
            await asyncio.sleep(.1)
            os.kill(media, 0)
            os.kill(child, 0)
            await sessions.release('session', stop=True)
            self.assertNotIn('session', sessions.jobs)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)
        # Outside the image, the host init reaps orphaned descendants asynchronously.
        async with asyncio.timeout(2):
            while True:
                try:
                    os.kill(media, 0)
                except ProcessLookupError:
                    break
                await asyncio.sleep(.01)

if __name__=='__main__':unittest.main()
