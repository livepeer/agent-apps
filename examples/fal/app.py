# /// script
# requires-python = ">=3.12"
# dependencies = ["aiohttp>=3.9,<4", "livepeer-gateway>=1.0.0,<2"]
# ///
"""Generate an image through Livepeer using Fal Flux Schnell."""

import argparse
import asyncio
import json
from secrets import token_hex

import aiohttp
from livepeer_gateway import reserve_session


async def generate(http, app_url, prompt):
    payload = {
        "model_id": "fal-ai/flux/schnell",
        "prompt": prompt,
        "image_size": {"width": 256, "height": 256},
        "num_inference_steps": 1,
        "num_images": 1,
    }
    async with http.post(f"{app_url}/generate", json=payload, allow_redirects=False) as response:
        if response.status != 202:
            raise RuntimeError(f"image submission returned HTTP {response.status}: {(await response.text())[:500]}")

    while True:
        async with http.post(f"{app_url}/heartbeat", json={}, allow_redirects=False) as response:
            if response.status != 200:
                raise RuntimeError(f"Heartbeat returned HTTP {response.status}")
        async with http.get(f"{app_url}/result", allow_redirects=False) as response:
            if response.status == 200:
                result = await response.json()
                if not result.get("url"):
                    raise ValueError("Fal result has no image URL")
                return result
            if response.status != 202:
                raise RuntimeError(f"image result returned HTTP {response.status}: {(await response.text())[:500]}")
        await asyncio.sleep(1)


async def run(args):
    async with await reserve_session(
        app="storyboard/fal-flux-schnell", orchestrators=[args.node_url], signer_url=args.signer_url,
    ) as session:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30), headers={"App-Job-Id": token_hex(32)},
        ) as http:
            async with asyncio.timeout(args.timeout):
                result = await generate(http, session.app_url.rstrip("/"), args.prompt)
        print(json.dumps(result, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prompt", help="Description of the image to generate")
    parser.add_argument("--node-url", default="http://127.0.0.1:8935", help="Livepeer Node base URL")
    parser.add_argument("--signer-url", help="Remote signer URL for a paid reservation")
    parser.add_argument("--timeout", type=int, default=180, help="Job deadline in seconds (default: 180)")
    args = parser.parse_args()
    if not args.prompt.strip():
        parser.error("prompt must contain text")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")

    try:
        asyncio.run(run(args))
    except (aiohttp.ClientError, OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"Fal example failed: {str(error) or 'request timed out'}\n")


if __name__ == "__main__":
    main()
