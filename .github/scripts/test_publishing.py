import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch
from urllib.error import HTTPError, URLError

import ghcr_image
import publish_release


REPOSITORY = "example/agent-apps"
SOURCE = f"https://github.com/{REPOSITORY}"
COMMIT = "a" * 40
TAG = f"main-{COMMIT}"
RELEASE_API = f"repos/{REPOSITORY}/releases/10"
TAG_REF = {"object": {"type": "commit", "sha": COMMIT}}
URL = f"https://github.com/{REPOSITORY}/releases/tag/{TAG}"


class RegistryTests(unittest.TestCase):
    def test_only_explicit_manifest_absence_allows_a_build(self):
        for status, code, allowed in (
            (404, "MANIFEST_UNKNOWN", True), (404, "DENIED", False), (403, "DENIED", False),
        ):
            with self.subTest(status=status, code=code):
                error = HTTPError("https://ghcr.io/", status, code, {}, io.BytesIO(
                    json.dumps({"errors": [{"code": code}]}).encode(),
                ))
                with patch.object(ghcr_image, "fetch", side_effect=[b'{"token":"token"}', error]):
                    if allowed:
                        self.assertIsNone(ghcr_image.resolve(REPOSITORY, COMMIT, SOURCE, "user:token", allow_missing=True))
                    else:
                        with self.assertRaises(HTTPError):
                            ghcr_image.resolve(REPOSITORY, COMMIT, SOURCE, "user:token", allow_missing=True)

    def test_existing_image_must_match_the_commit_platform_and_source(self):
        for architecture, revision, source, error in (
            ("amd64", COMMIT, SOURCE, None), ("arm64", COMMIT, SOURCE, "expected a linux/amd64 image"),
            ("amd64", "b" * 40, SOURCE, "expected a linux/amd64 image"),
            ("amd64", COMMIT, None, "expected an image from"),
        ):
            with self.subTest(architecture=architecture, revision=revision, source=source):
                config = json.dumps({
                    "os": "linux", "architecture": architecture,
                    "config": {"Labels": {
                        "org.opencontainers.image.revision": revision, "org.opencontainers.image.source": source,
                    }},
                }).encode()
                manifest = json.dumps({
                    "mediaType": ghcr_image.MANIFEST_TYPES[0], "config": {"digest": ghcr_image.digest(config)},
                }).encode()
                with patch.object(ghcr_image, "fetch", side_effect=[b'{"token":"token"}', manifest, config]):
                    if error is None:
                        actual = ghcr_image.resolve(REPOSITORY, COMMIT, SOURCE, "user:token", allow_missing=True)
                        self.assertEqual(actual, f"ghcr.io/{REPOSITORY}@{ghcr_image.digest(manifest)}")
                    else:
                        with self.assertRaisesRegex(ValueError, error):
                            ghcr_image.resolve(REPOSITORY, COMMIT, SOURCE, "user:token", allow_missing=True)

    def test_image_lookup_needs_only_registry_credentials(self):
        env = {
            "GH_TOKEN": "token",
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_SHA": COMMIT,
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_ACTOR": "user",
        }
        for kind in publish_release.IMAGES:
            with (
                self.subTest(kind=kind),
                patch.dict("os.environ", env, clear=True),
                patch("sys.argv", ["ghcr_image.py", kind, "--allow-missing"]),
                patch.object(ghcr_image, "resolve", return_value=None) as resolve,
            ):
                ghcr_image.main()
                resolve.assert_called_once_with(
                    f"{REPOSITORY}-{kind}", COMMIT, SOURCE, "user:token", allow_missing=True,
                )


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.images = {
            kind: f"ghcr.io/{REPOSITORY}-{kind}@sha256:" + "b" * 64 for kind in publish_release.IMAGES
        }
        self.assets = []
        for name in publish_release.ASSETS:
            if name in publish_release.TOML_ASSETS:
                kind = name.removesuffix(".toml")
                link = f"{SOURCE}/releases/download/{TAG}/{kind}.openapi.json"
                contents = f'openapi_url = "{link}"\n'.encode()
            else:
                contents = json.dumps({"openapi": "3.1.0", "info": {"title": name}}).encode()
            (self.directory / name).write_bytes(contents)
            self.assets.append({"name": name, "state": "uploaded", "digest": "sha256:" + hashlib.sha256(contents).hexdigest()})

        bundle = self.directory / publish_release.FLEET_DATA_ASSET
        self.download_url = f"{SOURCE}/releases/download/{TAG}/{bundle.name}"
        self.download = self.enterContext(patch.object(publish_release, "urlopen"))
        self.download.side_effect = lambda *_, **__: io.BytesIO(bundle.read_bytes())

    def publish(self):
        return publish_release.publish(REPOSITORY, COMMIT, self.directory, self.images)

    def test_resume_draft_uploads_only_missing_assets(self):
        with patch.object(publish_release, "gh", side_effect=[
            {"databaseId": 10, "isDraft": True}, TAG_REF, self.assets[:-1],
            None, self.assets, {"html_url": URL},
        ]) as gh:
            self.assertEqual(self.publish(), URL)
        self.assertEqual(gh.call_args_list[3], call(
            "release", "upload", TAG, str(self.directory / publish_release.FLEET_DATA_ASSET),
            "--repo", REPOSITORY, json_output=False,
        ))
        self.assertEqual(gh.call_args.args, ("api", "--method", "PATCH", RELEASE_API, "--input", "-"))
        payload = gh.call_args.kwargs["payload"]
        self.assertEqual(payload["make_latest"], "legacy")
        downloads = f"https://github.com/{REPOSITORY}/releases/download/{TAG}"
        for name in publish_release.ASSETS:
            self.assertIn(f"- [{name}]({downloads}/{name})\n", payload["body"])
        self.assertNotIn("Node payment compatibility", payload["body"])

    def test_failed_upload_keeps_the_release_in_draft(self):
        with patch.object(publish_release, "gh", side_effect=[
            None, None, TAG_REF, {"id": 10}, [], RuntimeError("upload failed"),
        ]) as gh:
            with self.assertRaisesRegex(RuntimeError, "upload failed"):
                self.publish()
        self.assertEqual(gh.call_args_list[2].kwargs["payload"]["sha"], COMMIT)
        self.assertTrue(gh.call_args_list[3].kwargs["payload"]["draft"])
        self.assertFalse(any("PATCH" in command.args for command in gh.call_args_list))

    def test_published_release_is_verified_without_writes(self):
        notes = publish_release.notes_for(REPOSITORY, TAG, COMMIT, self.images)
        with patch.object(publish_release, "gh", side_effect=[
            {"databaseId": 10, "isDraft": False}, {"object": {"type": "tag", "sha": "b" * 40}}, TAG_REF, self.assets,
            {"html_url": URL, "body": notes, "prerelease": False},
        ]) as gh:
            self.assertEqual(self.publish(), URL)
        self.download.assert_called_once_with(self.download_url, timeout=30)
        self.assertEqual(gh.call_args_list[2], call("api", f"repos/{REPOSITORY}/git/tags/" + "b" * 40))
        self.assertFalse(any("--method" in command.args or "upload" in command.args for command in gh.call_args_list))

    def test_tag_creation_failure_gives_the_recovery_target(self):
        with patch.object(publish_release, "gh", side_effect=[None, None, RuntimeError("Forbidden (HTTP 403)")]):
            with self.assertRaisesRegex(RuntimeError, f"push tag {TAG} at {COMMIT}"):
                self.publish()

    def test_mismatched_published_asset_is_preserved(self):
        self.assets[-1]["digest"] = "sha256:" + "c" * 64
        with patch.object(publish_release, "gh", side_effect=[
            {"databaseId": 10, "isDraft": False}, TAG_REF, self.assets,
        ]) as gh:
            with self.assertRaisesRegex(ValueError, r"existing release asset fleet-data-v1\.tar\.gz differs"):
                self.publish()
        self.assertEqual(gh.call_count, 3)

    def test_public_download_must_match_the_uploaded_bundle(self):
        self.download.side_effect = None
        self.download.return_value = io.BytesIO(b"incorrect bundle")
        with patch.object(publish_release, "gh", side_effect=[
            {"databaseId": 10, "isDraft": True}, TAG_REF, self.assets, {"html_url": URL},
        ]):
            with self.assertRaisesRegex(ValueError, "public download .* differs"):
                self.publish()

    def test_public_download_error_identifies_the_asset(self):
        self.download.side_effect = URLError("unavailable")
        with patch.object(publish_release, "gh", side_effect=[
            {"databaseId": 10, "isDraft": True}, TAG_REF, self.assets, {"html_url": URL},
        ]):
            with self.assertRaisesRegex(RuntimeError, "cannot verify public download .*fleet-data-v1.*unavailable"):
                self.publish()

    def test_toml_must_link_to_its_release_asset(self):
        (self.directory / "daydream.toml").write_text(
            f'openapi_url = "{SOURCE}/releases/download/{TAG}/tools.openapi.json"\n'
        )
        with patch.object(publish_release, "gh") as gh:
            with self.assertRaisesRegex(ValueError, r"daydream\.toml must link to the matching OpenAPI asset"):
                self.publish()
        gh.assert_not_called()
