# /// script
# requires-python = ">=3.12"
# dependencies = ["aiohttp>=3.9,<4", "livepeer-gateway>=1.0.0,<2"]
# ///
"""Trim a video URL through Livepeer and save the resulting MP4."""

import argparse
import asyncio
import math
import re
from pathlib import Path
from secrets import token_hex
from urllib.parse import urlsplit

import aiohttp
from livepeer_gateway import reserve_session


async def keep_alive(http, app_url):
    while True:
        async with http.post(f"{app_url}/heartbeat", json={}, allow_redirects=False) as response:
            if response.status != 200:
                raise RuntimeError(f"Heartbeat returned HTTP {response.status}")
        await asyncio.sleep(5)


async def download(http, app_url, artifact, file):
    path = artifact["url"]
    if not re.fullmatch(r"/artifacts/[0-9a-f]{32}", path):
        raise ValueError("expected a session-relative artifact URL")

    async with http.get(app_url + path, allow_redirects=False) as response:
        if response.status != 200:
            raise RuntimeError(f"Artifact download returned HTTP {response.status}")
        async for chunk in response.content.iter_chunked(64 * 1024):
            file.write(chunk)
        if file.tell() != artifact["size_bytes"]:
            raise ValueError("download size differs from the artifact manifest")


async def trim(http, app_url, args, file):
    params = {"source_url": args.source_url, "start_sec": args.start, "duration_sec": args.duration}
    async with http.post(f"{app_url}/ffmpeg-trim", json=params, allow_redirects=False) as response:
        if response.status != 202:
            raise RuntimeError(f"trim submission returned HTTP {response.status}: {(await response.text())[:500]}")

    while True:
        async with http.get(f"{app_url}/result", allow_redirects=False) as response:
            if response.status == 200:
                result = await response.json()
                break
            if response.status != 202:
                raise RuntimeError(f"trim result returned HTTP {response.status}: {(await response.text())[:500]}")
        await asyncio.sleep(1)

    artifact, = result["data"]["artifacts"]
    await download(http, app_url, artifact, file)


async def run(args):
    file = args.output.open("xb")
    downloaded = False
    try:
        with file:
            async with await reserve_session(
                app="ffmpeg-trim", orchestrators=[args.node_url], signer_url=args.signer_url,
            ) as session:
                app_url = session.app_url.rstrip("/")
                timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=15)
                async with (
                    aiohttp.ClientSession(timeout=timeout, headers={"App-Job-Id": token_hex(32)}) as http,
                    asyncio.timeout(args.timeout),
                    asyncio.TaskGroup() as tasks,
                ):
                    heartbeat = tasks.create_task(keep_alive(http, app_url))
                    await trim(http, app_url, args, file)
                    heartbeat.cancel()
                file.flush()
                downloaded = True
                print(f"Saved {args.output}", flush=True)
    finally:
        if not downloaded:
            args.output.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_url", help="Public HTTPS URL of the source video")
    parser.add_argument("--node-url", default="http://127.0.0.1:8935", help="Livepeer Node base URL")
    parser.add_argument("--signer-url", help="Remote signer URL for a paid reservation")
    parser.add_argument("--start", type=float, default=0, help="Start time in seconds (default: 0)")
    parser.add_argument("--duration", type=float, default=1, help="Clip duration in seconds (default: 1)")
    parser.add_argument("--timeout", type=int, default=180, help="Job deadline in seconds (default: 180)")
    parser.add_argument("-o", "--output", type=Path, default=Path("trimmed.mp4"), help="Output MP4 path")
    args = parser.parse_args()
    try:
        source = urlsplit(args.source_url)
    except ValueError:
        parser.error("invalid video URL")
    if source.scheme != "https" or not source.hostname:
        parser.error("source_url must be a public HTTPS URL")
    if source.username is not None:
        parser.error("source_url must not contain credentials")
    if not math.isfinite(args.start) or args.start < 0:
        parser.error("--start must be finite and nonnegative")
    if not math.isfinite(args.duration) or args.duration < 0.05:
        parser.error("--duration must be finite and at least 0.05 seconds")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")

    try:
        asyncio.run(run(args))
    except* (aiohttp.ClientError, OSError, RuntimeError, ValueError, KeyError) as errors:
        message = "\n".join(str(error) or "request timed out" for error in errors.exceptions)
        parser.exit(1, f"FFmpeg example failed: {message}\n")


if __name__ == "__main__":
    main()
