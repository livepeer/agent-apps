# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "aiohttp>=3.9,<4",
#     "livepeer-gateway @ git+https://github.com/livepeer/livepeer-python-gateway.git@7fce97b9cd0387a05771467d0fbfa86fdd1a1807",
# ]
# ///
"""Generate a song through Livepeer with Daydream's native Songs API."""

import argparse
import asyncio
from datetime import UTC, datetime
from secrets import token_hex

import aiohttp
from aiohttp.helpers import parse_http_date
from livepeer_gateway import reserve_session


async def run(args):
    async with (
        await reserve_session(
            token=args.token,
            app="daydream/music",
            discovery_url="https://controlcenter-api.livepeer.live/discovery",
        ) as session,
        aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30), headers={"App-Job-Id": token_hex(32)},
        ) as http,
        asyncio.timeout(args.timeout),
    ):
        songs_url = f"{session.app_url}/v1/songs"
        async with http.post(songs_url, json={"prompt": args.prompt, "duration": 10}, allow_redirects=False) as response:
            if response.status != 202:
                raise RuntimeError(f"Song submission returned HTTP {response.status}: {(await response.text())[:500]}")
            song_id = (await response.json())["id"]

        delay = 2
        while True:
            await asyncio.sleep(delay)
            delay = 2
            async with http.get(f"{songs_url}/{song_id}", allow_redirects=False) as response:
                if response.status in (408, 429, 500, 503):
                    retry_after = response.headers.get("Retry-After", "")
                    if retry_after.isdecimal():
                        delay = max(delay, float(retry_after))
                    elif retry_at := parse_http_date(retry_after):
                        delay = max(delay, (retry_at - datetime.now(UTC)).total_seconds())
                    continue
                if response.status != 200:
                    raise RuntimeError(f"Song poll returned HTTP {response.status}")
                song = await response.json()
            if song["status"] == "failed":
                raise RuntimeError(f"Song generation failed: {song.get('error')}")
            if song["status"] == "done":
                print(song["takes"][0]["mp3_url"])
                return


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
        parser.exit(1, f"Daydream Songs example failed: {str(error) or 'request timed out'}\n")


if __name__ == "__main__":
    main()
