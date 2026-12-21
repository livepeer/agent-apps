# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "aiohttp>=3.9,<4",
#     "livepeer-gateway @ git+https://github.com/livepeer/livepeer-python-gateway.git@7fce97b9cd0387a05771467d0fbfa86fdd1a1807",
# ]
# ///
"""Generate a Daydream song with Livepeer's managed generation API."""

import argparse
import asyncio
from secrets import token_hex

import aiohttp
from livepeer_gateway import reserve_session


async def run(args):
    async with (
        await reserve_session(
            token=args.token,
            app="daydream/livepeer",
            discovery_url="https://controlcenter-api.livepeer.live/discovery",
        ) as session,
        aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30), headers={"App-Job-Id": token_hex(32)},
        ) as http,
        asyncio.timeout(args.timeout),
    ):
        async with http.post(
            f"{session.app_url}/generate", json={"prompt": args.prompt, "duration": 10}, allow_redirects=False,
        ) as response:
            if response.status != 202:
                raise RuntimeError(f"Song submission returned HTTP {response.status}: {(await response.text())[:500]}")

        while True:
            async with http.post(f"{session.app_url}/heartbeat", json={}, allow_redirects=False) as response:
                if response.status != 200:
                    raise RuntimeError(f"Heartbeat returned HTTP {response.status}")
            async with http.get(f"{session.app_url}/result", allow_redirects=False) as response:
                if response.status == 200:
                    print((await response.json())["url"])
                    return
                if response.status != 202:
                    raise RuntimeError(f"Song result returned HTTP {response.status}: {(await response.text())[:500]}")
                progress = (await response.json()).get("progress", {})
                if progress.get("status") == "done":
                    print(progress["takes"][0]["mp3_url"])
                    return
            await asyncio.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prompt", help="Description of the song to generate")
    parser.add_argument("--token", required=True, help="Base64 Livepeer Gateway token with signer configuration")
    parser.add_argument("--timeout", type=int, default=180, help="Job deadline in seconds (default: 180)")
    args = parser.parse_args()
    if not args.prompt.strip() or len(args.prompt.strip()) > 400:
        parser.error("prompt must contain 1 to 400 characters")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    try:
        asyncio.run(run(args))
    except (aiohttp.ClientError, OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"Daydream managed example failed: {str(error) or 'request timed out'}\n")


if __name__ == "__main__":
    main()
