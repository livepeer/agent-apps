"""Resolve a commit tag in GHCR and verify its image config."""

import argparse
import base64
import hashlib
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)


def fetch(url, authorization, accept=None):
    request = Request(url)
    request.add_unredirected_header("Authorization", authorization)
    if accept:
        request.add_header("Accept", accept)
    with urlopen(request, timeout=30) as response:
        return response.read()


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def require_private(package, repository, api_url, token):
    authorization = f"Bearer {token}"
    repo = json.loads(fetch(f"{api_url}/repos/{repository}", authorization))
    namespace = {"Organization": "orgs", "User": "users"}[repo["owner"]["type"]]
    owner, name = package.split("/")
    try:
        metadata = json.loads(fetch(f"{api_url}/{namespace}/{owner}/packages/container/{name}", authorization))
    except HTTPError as error:
        if error.code == 404:
            # New packages start private. The user endpoint only exposes public packages.
            return
        raise
    if metadata["visibility"] != "private":
        raise ValueError(f"standalone package has {metadata['visibility']} visibility; expected private")


def resolve(package, commit, source, credentials, *, allow_missing):
    scope = "pull,push" if allow_missing else "pull"
    query = urlencode({"service": "ghcr.io", "scope": f"repository:{package}:{scope}"})
    auth = "Basic " + base64.b64encode(credentials.encode()).decode()
    token = json.loads(fetch(f"https://ghcr.io/token?{query}", auth))["token"]
    bearer = f"Bearer {token}"
    base = f"https://ghcr.io/v2/{package}"
    try:
        raw_manifest = fetch(f"{base}/manifests/sha-{commit}", bearer, ", ".join(MANIFEST_TYPES))
    except HTTPError as error:
        if allow_missing and error.code == 404:
            codes = {item["code"] for item in json.load(error)["errors"]}
            if codes and codes <= {"MANIFEST_UNKNOWN", "NAME_UNKNOWN"}:
                return None
        raise

    manifest = json.loads(raw_manifest)
    if manifest.get("mediaType") not in MANIFEST_TYPES:
        raise ValueError("expected a single image manifest")
    config_digest = manifest["config"]["digest"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", config_digest):
        raise ValueError("invalid image config digest")
    raw_config = fetch(f"{base}/blobs/{config_digest}", bearer)
    if digest(raw_config) != config_digest:
        raise ValueError("image config does not match its digest")
    config = json.loads(raw_config)
    labels = config["config"].get("Labels") or {}
    if (config["os"], config["architecture"], labels.get("org.opencontainers.image.revision")) != (
        "linux", "amd64", commit,
    ):
        raise ValueError(f"expected a linux/amd64 image of {commit}")
    if labels.get("org.opencontainers.image.source") != source:
        raise ValueError(f"expected an image from {source}")
    return f"ghcr.io/{package}@{digest(raw_manifest)}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("runtime", "fal", "tool-adapter", "ffmpeg"))
    parser.add_argument("--allow-missing", action="store_true")
    args = parser.parse_args()

    try:
        token = os.environ["GH_TOKEN"]
        repository = os.environ["GITHUB_REPOSITORY"]
        commit = os.environ["GITHUB_SHA"]
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            parser.error("expected the full commit SHA")
        package = f"{repository.lower()}-{args.kind}"
        source = f"{os.environ['GITHUB_SERVER_URL']}/{repository}"
        if args.kind != "runtime":
            require_private(package, repository, os.environ["GITHUB_API_URL"], token)
        credentials = f"{os.environ['GITHUB_ACTOR']}:{token}"
        reference = resolve(package, commit, source, credentials, allow_missing=args.allow_missing)
    except (KeyError, ValueError, URLError) as error:
        parser.exit(1, f"{args.kind} image: {error}\n")
    if reference:
        print(reference)


if __name__ == "__main__":
    main()
