"""Bound a job's lifetime, including orphaned children in its process group."""
import asyncio
import os
import signal


async def run(argv, stdin, timeout, env=None, started=None, *, stderr=asyncio.subprocess.DEVNULL):
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=stderr, env=env, start_new_session=True,
    ))
    try:
        process = await asyncio.shield(spawn)
        if started is not None:
            started(process.pid)
        output, _ = await asyncio.wait_for(process.communicate(stdin), timeout)
        return process.returncode, output
    finally:
        await finish_cleanup(_cleanup_spawn(spawn))


async def finish_cleanup(cleanup):
    task = asyncio.create_task(cleanup)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


async def _cleanup_spawn(spawn):
    # Cancellation can arrive after the OS starts the process but before asyncio returns it.
    try:
        process = await spawn
    except Exception:
        return
    await _cleanup_group(process)


async def _cleanup_group(process):
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), 1)
        except asyncio.TimeoutError:
            pass
    # The worker can exit or crash while its FFmpeg child is still running.
    # Clean the group even when communicate() already reaped its leader.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    await process.wait()
    deadline = asyncio.get_running_loop().time() + 1
    while True:
        try:
            child, _ = os.waitpid(-process.pid, os.WNOHANG)
        except ChildProcessError:
            break
        if child:
            continue
        if asyncio.get_running_loop().time() >= deadline:
            raise RuntimeError('job group cleanup incomplete')
        await asyncio.sleep(.01)
