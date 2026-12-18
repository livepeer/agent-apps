"""Publish verified definitions and image references as a GitHub Release."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tomllib
from urllib.request import urlopen


TOML_ASSETS = ("fal.toml", "tools.toml", "daydream.toml", "daydream-livepeer.toml")
OPENAPI_ASSETS = tuple(name.removesuffix(".toml") + ".openapi.json" for name in TOML_ASSETS)
FLEET_DATA_ASSET = "fleet-data-v1.tar.gz"
ASSETS = TOML_ASSETS + OPENAPI_ASSETS + (FLEET_DATA_ASSET,)
IMAGES = ("runtime", "fal", "tool-adapter", "ffmpeg")


def gh(*args, payload=None, missing=None, json_output=True):
    result = subprocess.run(
        ["gh", *args], capture_output=True, text=True,
        input=json.dumps(payload) if payload is not None else None,
    )
    if result.returncode:
        message = result.stderr.strip()
        if missing and message.endswith(missing):
            return None
        raise RuntimeError(message or f"gh {args[0]} failed with exit {result.returncode}")
    return json.loads(result.stdout) if json_output and result.stdout else None


def notes_for(repository, tag, commit, images):
    lines = [
        f"Build of `{commit}` for `linux/amd64`.", "",
        "## Container images", "", "| Image | Pull reference |", "| --- | --- |",
    ]
    lines.extend(f"| {kind} | `{images[kind]}` |" for kind in IMAGES)
    lines.extend([
        "", "## Control Center definitions", "",
        "The definitions use the runtime image above.", "",
    ])
    download = f"https://github.com/{repository}/releases/download/{tag}"
    lines.extend(f"- [{name}]({download}/{name})" for name in TOML_ASSETS)
    lines.extend(["", "## App session OpenAPI specifications", ""])
    lines.extend(f"- [{name}]({download}/{name})" for name in OPENAPI_ASSETS)
    lines.extend(["", "## Fleet data", "",
                  f"- [{FLEET_DATA_ASSET}]({download}/{FLEET_DATA_ASSET})"])
    return "\n".join(lines) + "\n"


def publish(repository, commit, directory, images):
    tag = f"main-{commit}"
    repo_api = f"repos/{repository}"
    files = {name: directory / name for name in ASSETS}
    checksums = {
        name: "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        for name, path in files.items()
    }
    download = f"https://github.com/{repository}/releases/download/{tag}"
    for name in TOML_ASSETS:
        kind = name.removesuffix(".toml")
        definition = tomllib.loads(files[name].read_text(encoding="utf-8"))
        if definition.get("openapi_url") != f"{download}/{kind}.openapi.json":
            raise ValueError(f"{name} must link to the matching OpenAPI asset on release {tag}")
    notes = notes_for(repository, tag, commit, images)

    release = gh("release", "view", tag, "--repo", repository, "--json", "databaseId,isDraft",
                 missing="release not found")
    tag_ref = gh("api", f"{repo_api}/git/ref/tags/{tag}", missing="(HTTP 404)")
    draft = release is None or release["isDraft"]
    if tag_ref is None and draft:
        try:
            tag_ref = gh("api", "--method", "POST", f"{repo_api}/git/refs", "--input", "-", payload={
                "ref": f"refs/tags/{tag}", "sha": commit,
            })
        except RuntimeError as error:
            raise RuntimeError(
                f"{error}\nIf GitHub denied tag creation, push tag {tag} at {commit} with an authorized "
                "credential, then rerun the release job."
            ) from error
    target = tag_ref["object"] if tag_ref else {}
    while target.get("type") == "tag":
        target = gh("api", f"{repo_api}/git/tags/{target['sha']}")["object"]
    if (target.get("type"), target.get("sha")) != ("commit", commit):
        raise ValueError(f"tag {tag} does not point to {commit}")

    if release is None:
        release_info = gh("api", "--method", "POST", f"{repo_api}/releases", "--input", "-", payload={
            "tag_name": tag, "target_commitish": commit, "name": f"Agent apps · {commit[:12]}",
            "body": notes, "draft": True, "prerelease": False,
        })
        release_api = f"{repo_api}/releases/{release_info['id']}"
    else:
        release_api = f"{repo_api}/releases/{release['databaseId']}"

    assets = {asset["name"]: asset for asset in gh("api", f"{release_api}/assets")}
    if assets.keys() - files.keys():
        raise ValueError(f"unexpected files on release {tag}")
    missing = []
    for name, path in files.items():
        asset = assets.get(name)
        if asset and asset["state"] == "starter" and draft:
            # GitHub can leave an empty placeholder after a failed upload.
            gh("api", "--method", "DELETE", f"{repo_api}/releases/assets/{asset['id']}")
            asset = None
        if asset is None:
            missing.append(str(path))
        elif asset["state"] != "uploaded" or asset["digest"] != checksums[name]:
            raise ValueError(f"existing release asset {name} differs from the verified file")

    if draft and missing:
        gh("release", "upload", tag, *missing, "--repo", repository, json_output=False)
        assets = {asset["name"]: asset for asset in gh("api", f"{release_api}/assets")}
    if {name: asset["digest"] for name, asset in assets.items() if asset["state"] == "uploaded"} != checksums:
        raise ValueError(f"release {tag} is missing verified assets")

    if draft:
        release_info = gh("api", "--method", "PATCH", release_api, "--input", "-", payload={
            "body": notes, "draft": False, "prerelease": False, "make_latest": "legacy",
        })
    else:
        release_info = gh("api", release_api)
        if release_info["prerelease"] or release_info["body"].strip() != notes.strip():
            raise ValueError(f"published release {tag} differs from the verified release notes")

    # Check the same unauthenticated download fleet readers will use.
    expected_size = files[FLEET_DATA_ASSET].stat().st_size
    url = f"{download}/{FLEET_DATA_ASSET}"
    try:
        with urlopen(url, timeout=30) as response:
            data = response.read(expected_size + 1)
    except OSError as error:
        raise RuntimeError(f"cannot verify public download {url}: {error}. Rerun the release job to verify it.") from error
    if "sha256:" + hashlib.sha256(data).hexdigest() != checksums[FLEET_DATA_ASSET]:
        raise ValueError(f"public download of {FLEET_DATA_ASSET} differs from the verified asset")
    return release_info["html_url"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("definitions", type=Path)
    parser.add_argument("references", type=Path)
    args = parser.parse_args()
    images = dict(line.split("\t") for line in args.references.read_text().splitlines())
    try:
        url = publish(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"], args.definitions, images)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(url)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
        summary.write(f"[Verified fleet data, app definitions, OpenAPI specs, and image digests]({url})\n")


if __name__ == "__main__":
    main()
