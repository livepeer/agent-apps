"""Exercise managed admission and both backends through the actual HTTP entrypoint."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

import entry
import supervise

FAL_APPS = {"text": "storyboard/fal-gemini-text", "image": "storyboard/fal-flux-3-image-t2i"}
TOOL_APPS = {"probe": "ffprobe-info", "trim": "ffmpeg-trim"}


class Provider:
    def __init__(self):
        self.started = asyncio.Event()
        self.accept = asyncio.Event()
        self.polling = asyncio.Event()
        self.finish = asyncio.Event()
        self.cancelling = asyncio.Event()
        self.allow_cancel = asyncio.Event()
        self.calls = 0

    async def submit(self):
        self.calls += 1
        self.started.set()
        await self.accept.wait()
        return self

    async def iter_events(self, **kwargs):
        self.polling.set()
        yield SimpleNamespace()
        await self.finish.wait()

    async def get(self, **kwargs):
        return {"text": "ok", "images": [{"url": "https://example.invalid/image.jpg"}]}

    async def cancel(self):
        self.cancelling.set()
        await self.allow_cancel.wait()


class EntrypointTests(unittest.IsolatedAsyncioTestCase):
    def configure(self, kind="tools", *, capacity=None, history=100000, apps=None):
        context = Path(os.environ.get("RUNTIME_APP_TEST_CONTEXT", "/app"))
        self.assertTrue((context / "fal_app.py").is_file(), "run in the app image or set RUNTIME_APP_TEST_CONTEXT")
        self.enterContext(patch.object(sys, "path", [str(context), *sys.path]))
        self.enterContext(patch.object(entry, "HERE", context))
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(tempfile, "gettempdir", return_value=directory))
        config = entry.load_config(kind)
        if apps is not None:
            config["routes"] = [{"name": name, "path": f"/{key}"} for key, name in apps.items()]
        if capacity is not None:
            config["capacity"] = capacity
        if apps is not None or capacity is not None:
            self.enterContext(patch.object(entry, "load_config", return_value=config))
        paths = {route["name"]: route["path"] for route in config["routes"]}
        selected_apps = apps or (TOOL_APPS if kind == "tools" else FAL_APPS)
        self.paths = {key: paths[name] for key, name in selected_apps.items()}
        self.enterContext(patch.dict(os.environ, {
            "BACKEND_KIND": kind,
            "LR_APP_SESSION_HISTORY_LIMIT": str(history),
            "LR_TOOL_LEASE_S": "60",
            "FAL_KEY": "test-key",
            "GOOGLE_CREDENTIALS_JSON": "test-credentials",
        }))
        os.environ.pop("ORCH_SECRET", None)
        os.environ.pop("ORCH_URL", None)

    async def start(self, kind="tools", **options):
        self.configure(kind, **options)
        app = entry.create_app()
        self.sessions = app[entry.SESSIONS_KEY]
        self.client = await self.enterAsyncContext(TestClient(TestServer(app)))

    async def call(self, method, suffix, *, sid="one", path=None, route=None, **kwargs):
        path = path or next(iter(self.paths))
        return await self.client.request(method, f"{self.paths[path]}{suffix}", headers={
            "Livepeer-Session-Id": sid,
            "Livepeer-Runner-Route": route or path,
            "Livepeer-Session-Control": "http://unreachable.invalid/stop",
        }, **kwargs)

    async def expire(self, sid, *, path=None):
        self.sessions.jobs[sid].deadline = asyncio.get_running_loop().time() - 1
        response = await self.call("GET", "/status", sid=sid, path=path)
        self.assertEqual(response.status, 410)

    async def generate(self, sid, path="text"):
        model = "fal-ai/any-llm" if path == "text" else "blackforestlabs/flux-3/text-to-image"
        response = await self.call("POST", "/generate", sid=sid, path=path, json={"model_id": model, "prompt": sid})
        self.assertEqual(response.status, 202, await response.text())
        return self.sessions.jobs[sid]

    async def test_managed_admission_and_history(self):
        await self.start(history=2)
        self.assertEqual((await self.client.get("/health")).status, 200)
        for path in ("/heartbeat", f"{self.paths['probe']}/admin", f"{self.paths['probe']}/ffmpeg-trim",
                     "/_livepeer/events", "/_livepeer/drained"):
            self.assertEqual((await self.client.post(path)).status, 404)
        self.assertEqual((await self.call("POST", "/heartbeat", sid="../bad")).status, 404)
        self.assertEqual((await self.client.post(f"{self.paths['probe']}/heartbeat",
                                                 headers={"Livepeer-Session-Id": "missing-route"})).status, 404)
        for bad_values in (["not-a-key"], ["ab" * 32, "cd" * 32]):
            response = await self.client.post(f"{self.paths['probe']}/heartbeat", headers=[
                ("Livepeer-Session-Id", "legacy"), ("Livepeer-Runner-Route", "probe"),
                *(("App-Job-Id", value) for value in bad_values),
            ])
            self.assertEqual(response.status, 400)
        self.assertFalse(self.sessions.jobs)

        self.assertEqual((await self.call("POST", "/heartbeat", sid="old")).status, 200)
        self.assertEqual((await self.call("POST", "/heartbeat", sid="old", path="trim", route="probe")).status, 404)
        self.assertEqual((await self.call("POST", "/heartbeat", sid="old", route="trim")).status, 404)
        self.assertEqual((await self.call("POST", "/heartbeat", sid="closed")).status, 200)
        old = self.sessions.jobs["old"]
        await self.expire("closed")
        self.assertEqual((await self.call("GET", "/result", sid="closed")).status, 410)
        self.assertEqual((await self.call("GET", "/result", sid="closed", path="trim", route="probe")).status, 404)
        self.assertEqual((await self.call("POST", "/heartbeat", sid="new")).status, 200)
        self.assertEqual((await self.call("GET", "/status", sid="old")).status, 200)
        self.assertIs(self.sessions.jobs["old"], old)
        self.assertEqual((await self.call("POST", "/heartbeat", sid="closed")).status, 410)
        await self.expire("old")
        self.assertEqual((await self.call("POST", "/heartbeat", sid="old")).status, 200)
        self.assertIsNot(self.sessions.jobs["old"], old)

    async def test_fal_execution_limit_across_aliases(self):
        await self.start("fal")
        import fal_app

        provider = Provider()
        provider.accept.set()

        async def submit(model, arguments, **kwargs):
            return await provider.submit()

        with patch.object(fal_app.fal_client, "submit_async", submit):
            jobs = [await self.generate("one"), await self.generate("two"), await self.generate("three", "image")]
            await asyncio.wait_for(provider.polling.wait(), 1)
            self.assertEqual(provider.calls, 2)
            provider.finish.set()
            await asyncio.wait_for(asyncio.gather(*(job.execution for job in jobs)), 1)
            self.assertEqual(provider.calls, 3)
            for job, path in zip(jobs, ("text", "text", "image")):
                response = await self.call("GET", "/result", sid=job.session_id, path=path)
                self.assertEqual(response.status, 200)

    async def test_a_shared_app_runs_only_the_models_this_host_lists(self):
        """LPA-819 d2: a shared price-step app on a Control Center host runs a model this host serves (LR_FAL_MODELS,
        which fal.toml sets to the models it lists), at the shared price, and refuses any other capability before
        fal. The image's routes list Flux 3's app too: the operator removed it from LR_FAL_MODELS (and
        from fal.toml), so a shared app must not run it (review 2026-12-17: the routes cannot tell)."""
        self.enterContext(patch.dict(os.environ, {"LR_FAL_MODELS": "gpt-image"}))
        await self.start("fal", apps={"gpt": "storyboard/fal-gpt-image", "flux": FAL_APPS["image"],
                                      "shared": "storyboard/falpay-c121"})
        import fal_app

        calls = []

        async def submit(model, arguments, **kwargs):
            calls.append((model, arguments))
            raise RuntimeError("provider not reachable in this test")

        models = json.loads((entry.HERE / "models.json").read_text())["models"]
        gpt = {"model_id": models["gpt-image"]["model_id"], "prompt": "p", "capability": "gpt-image"}
        with patch.object(fal_app.fal_client, "submit_async", submit):
            response = await self.call("POST", "/generate", sid="a", path="shared",
                                       json={"model_id": models["flux-3-image-t2i"]["model_id"], "prompt": "p",
                                             "capability": "flux-3-image-t2i"})
            self.assertEqual(response.status, 422, await response.text())
            self.assertEqual((await response.json())["code"], "shared_refused")
            response = await self.call("POST", "/generate", sid="b", path="shared", json=gpt)
            self.assertEqual(response.status, 202, await response.text())
            await asyncio.sleep(0.05)
        self.assertEqual([m for m, _ in calls], [models["gpt-image"]["model_id"]])
        self.assertNotIn("capability", calls[0][1])

    async def test_variant_of_paused_base_checks_cost_in_phase_two(self):
        self.enterContext(patch.dict(os.environ, {"FAL_SIZE_VARIANTS": "1", "FAL_PRICE_GUARD": "log"}))
        await self.start("fal", apps={"variant": "storyboard/fal-flux-2-lora--4mp"})
        import fal_app

        provider = Provider()
        provider.accept.set()
        provider.finish.set()
        payload = {"model_id": "fal-ai/flux-2/lora", "prompt": "p"}
        with patch.object(fal_app.fal_client, "submit_async", return_value=provider) as submit:
            response = await self.call("POST", "/generate", sid="oversize", json={
                **payload, "image_size": {"width": 2304, "height": 2304},
            })
            self.assertEqual(response.status, 413, await response.text())
            submit.assert_not_called()
            response = await self.call("POST", "/generate", sid="fits", json={
                **payload, "image_size": {"width": 1024, "height": 1024},
            })
            self.assertEqual(response.status, 202, await response.text())
            await asyncio.wait_for(self.sessions.jobs["fits"].execution, 1)
            submit.assert_awaited_once()

    async def test_variant_of_paused_base_sends_priced_defaults(self):
        self.enterContext(patch.dict(os.environ, {"FAL_SIZE_VARIANTS": "0", "FAL_PRICE_GUARD": "log"}))
        await self.start("fal", apps={"variant": "storyboard/fal-seedance-25-t2v--480p12s"})
        import fal_app

        provider = Provider()
        provider.accept.set()
        provider.finish.set()
        with patch.object(fal_app.fal_client, "submit_async", return_value=provider) as submit:
            response = await self.call("POST", "/generate", json={
                "model_id": "bytedance/seedance-2.5/text-to-video", "prompt": "p",
            })
            self.assertEqual(response.status, 202, await response.text())
            job = self.sessions.jobs["one"]
            await asyncio.wait_for(job.execution, 1)
            submit.assert_awaited_once()
            self.assertEqual(submit.await_args.kwargs["arguments"]["duration"], "5")
            self.assertEqual(job.backend.slots.limits["seedance-25-t2v"], 4)

    async def test_shared_apps_run_no_model_when_the_host_does_not_say_which_it_serves(self):
        os.environ.pop("LR_FAL_MODELS", None)
        await self.start("fal", apps={"gpt": "storyboard/fal-gpt-image", "shared": "storyboard/falpay-c121"})
        models = json.loads((entry.HERE / "models.json").read_text())["models"]
        gpt = {"model_id": models["gpt-image"]["model_id"], "prompt": "p", "capability": "gpt-image"}
        response = await self.call("POST", "/generate", sid="a", path="shared", json=gpt)
        self.assertEqual(response.status, 422, await response.text())
        self.assertEqual((await response.json())["code"], "shared_refused")

    async def test_fal_keeps_capacity_until_late_cancellation_finishes(self):
        await self.start("fal", capacity=1)
        import fal_app

        for mode in ("expiry", "timeout", "polling"):
            with self.subTest(mode=mode):
                first, queued, second = Provider(), Provider(), Provider()
                first_id, queued_id, second_id = (f"{mode}-{suffix}" for suffix in ("first", "queued", "next"))
                providers = {first_id: first, queued_id: queued, second_id: second}

                async def submit(model, arguments, **kwargs):
                    return await providers[arguments["prompt"]].submit()

                # Unblock all provider calls on test failure before app shutdown.
                for provider in providers.values():
                    for event in (provider.accept, provider.finish, provider.allow_cancel):
                        self.addAsyncCleanup(self.unblock, event)
                with patch.object(fal_app.fal_client, "submit_async", submit), patch.object(
                    fal_app, "CLIENT_TIMEOUT_S", .03 if mode == "timeout" else None,
                ):
                    if mode == "polling":
                        first.accept.set()
                    job = await self.generate(first_id)
                    await asyncio.wait_for(first.started.wait(), 1)
                    await self.generate(queued_id, "image")
                    await self.expire(queued_id, path="image")
                    if mode == "timeout":
                        await asyncio.wait_for(job.execution, 1)
                        self.assertEqual(job.result.status, 502)
                        fal_app.CLIENT_TIMEOUT_S = None
                    elif mode == "expiry":
                        await self.expire(first_id)
                    else:
                        await asyncio.wait_for(first.polling.wait(), 1)
                        self.sessions.release_soon(first_id)

                    next_job = await self.generate(second_id, "image")
                    self.assertFalse(second.started.is_set())
                    first.accept.set()
                    await asyncio.wait_for(first.cancelling.wait(), 1)
                    self.assertFalse(second.started.is_set())
                    first.allow_cancel.set()
                    await asyncio.wait_for(second.started.wait(), 1)
                    self.assertEqual(queued.calls, 0)
                    second.accept.set()
                    second.finish.set()
                    await asyncio.wait_for(next_job.execution, 1)

    @staticmethod
    async def unblock(event):
        event.set()

    async def test_tool_artifacts_are_scoped_and_expire(self):
        from livepeer_tool_adapter.config import ToolCapability

        from_dict = ToolCapability.from_dict
        with patch.object(ToolCapability, "from_dict",
                          side_effect=lambda row: from_dict({**row, "price_usd": 0.002381})):
            await self.start()
        content = b"artifact bytes" * 10000

        async def worker(command, payload, timeout, env):
            self.assertFalse({"FAL_KEY", "GOOGLE_CREDENTIALS_JSON", "GOOGLE_APPLICATION_CREDENTIALS"} & env.keys())
            output = Path(json.loads(payload)["work_dir"]) / "result.json"
            output.write_bytes(content)
            return 0, json.dumps({"_output_abs_path": str(output), "output_prefix": "ingest/tool-edit"}).encode()

        with patch.object(supervise, "run", side_effect=worker) as process:
            body = {"source_url": "test"}
            for _ in range(2):
                self.assertEqual((await self.call("POST", "/ffprobe-info", json=body)).status, 202)
            self.assertEqual((await self.call("POST", "/ffprobe-info", json={})).status, 409)
            job = self.sessions.jobs["one"]
            await job.execution
            process.assert_awaited_once()
        response = await self.call("GET", "/result")
        data = (await response.json())["data"]
        self.assertEqual(data["output_prefix"], "ingest/tool-edit")
        self.assertNotIn("configured_fixed_price_usd", data)
        self.assertNotIn("cost_paid_wei", data)
        artifact, = data["artifacts"]
        self.assertEqual((artifact["filename"], artifact["size_bytes"], artifact["content_type"]),
                         ("result.json", len(content), "application/json"))
        url = artifact["url"]
        response = await self.call("GET", url)
        self.assertEqual(await response.read(), content)
        self.assertEqual(response.content_length, len(content))
        self.assertEqual((await self.call("GET", url, sid="other")).status, 404)
        self.assertEqual((await self.call("GET", url, path="trim")).status, 404)
        directory = job.backend.artifacts.work_dir
        output = directory / artifact["filename"]
        output.unlink()
        output.symlink_to("/etc/passwd")
        self.assertEqual((await self.call("GET", url)).status, 404)
        await self.expire("one")
        self.assertFalse(directory.exists())
        self.assertEqual((await self.call("GET", url)).status, 410)

    async def test_keyed_artifact_survives_completion_and_cleans_up_without_requests(self):
        self.enterContext(patch.dict(os.environ, {"LR_APP_SESSION_COMPLETION": "1", "LR_ACCEPT_LEGACY_SESSION_ID": "0"}))
        await self.start()
        key = "ab" * 32
        headers = {"App-Job-Id": key, "Livepeer-Runner-Route": "probe"}
        base = self.paths["probe"]
        marker = "Livepeer-Session-Complete"

        async def worker(command, payload, timeout, env):
            output = Path(json.loads(payload)["work_dir"]) / "result.json"
            output.write_bytes(b"artifact")
            return 0, json.dumps({"_output_abs_path": str(output)}).encode()

        self.assertEqual((await self.client.get(base + "/result", headers=headers)).status, 404)
        self.assertEqual((await self.client.post(base + "/heartbeat", headers=headers)).status, 200)
        self.assertEqual((await self.client.get(base + "/result", headers=headers)).status, 404)
        with patch.object(supervise, "run", side_effect=worker) as run:
            for _ in range(2):
                response = await self.client.post(base + "/ffprobe-info", headers=headers, json={})
                self.assertEqual(response.status, 202)
                self.assertNotIn(marker, response.headers)
                self.assertNotEqual((await response.json())["session_id"], key)
            job, = self.sessions.jobs.values()
            await job.execution
            run.assert_awaited_once()

        head = await self.client.head(base + "/result", headers=headers)
        self.assertNotIn(marker, head.headers)
        response = await self.client.get(base + "/result", headers=headers)
        self.assertEqual(response.headers[marker], "idle")
        artifact, = (await response.json())["data"]["artifacts"]
        downloaded = await self.client.get(base + artifact["url"], headers=headers)
        self.assertEqual(await downloaded.read(), b"artifact")
        self.assertEqual(downloaded.headers["Cache-Control"], "no-store")
        self.assertNotIn(marker, downloaded.headers)
        self.assertEqual((await self.client.post(self.paths["trim"] + "/job/stop", headers=headers)).status, 404)
        self.assertEqual((await self.call("POST", "/heartbeat")).status, 400)

        old_deadline = job.deadline
        self.sessions.lease_s = .05
        self.assertEqual((await self.client.post(base + "/heartbeat", headers=headers)).status, 200)
        self.sessions._expire(job, old_deadline)
        self.assertNotEqual(job.state, "released")
        await asyncio.wait_for(job.changed.wait(), 1)
        await asyncio.gather(*self.sessions.cleanups)
        self.assertFalse(job.backend.artifacts.work_dir.exists())
        self.assertFalse(self.sessions.jobs)
        expired = await self.client.post(base + "/job/stop", headers=headers)
        self.assertEqual(expired.status, 410)
        self.assertNotIn(marker, expired.headers)

    async def test_tool_failures_and_cancellation_remove_outputs(self):
        await self.start(capacity=1)
        started = asyncio.Event()
        run_worker = supervise.run

        async def worker(command, payload, timeout, env):
            req = json.loads(payload)
            output = Path(req["work_dir"]) / "result.json"
            output.write_bytes(b"output")
            if req["params"]["mode"] == "returned":
                return await run_worker(command, payload, timeout, env)
            if req["params"]["mode"] == "error":
                return 1, b"failure"
            if req["params"]["mode"] == "oversized_stdout":
                return 0, b" " * (1024 * 1024 + 1)
            if req["params"]["mode"] == "oversized":
                with output.open("wb") as target:
                    target.truncate(128 * 1024 * 1024 + 1)
                return 0, json.dumps({"_output_abs_path": str(output)}).encode()
            started.set()
            await asyncio.Event().wait()

        with (
            patch.object(supervise, "run", side_effect=worker),
            self.assertLogs("livepeer_tool_adapter.jobs", level="WARNING") as logs,
        ):
            for mode, status in (("returned", 400), ("error", 500), ("oversized_stdout", 500),
                                 ("oversized", 502), ("cancel", None)):
                response = await self.call("POST", "/ffprobe-info", sid=mode, json={"mode": mode})
                self.assertEqual(response.status, 202)
                job = self.sessions.jobs[mode]
                if mode == "cancel":
                    await asyncio.wait_for(started.wait(), 1)
                    for _ in range(2):
                        reply = await self.call("POST", "/ffprobe-info", sid="invalid", json=[])
                        self.assertEqual(reply.status, 202)
                    await asyncio.wait_for(self.sessions.jobs["invalid"].execution, 1)
                    self.assertEqual((await self.call("GET", "/result", sid="invalid")).status, 400)
                    await self.expire(mode)
                else:
                    await job.execution
                    for _ in range(2):
                        result = await self.call("GET", "/result", sid=mode)
                        self.assertEqual(result.status, status)
                        if status == 500:
                            self.assertEqual(result.content_type, "application/json")
                            self.assertEqual(await result.read(), b'{"error": "tool job failed"}')
                self.assertFalse(job.backend.artifacts.work_dir.exists())

        events = [json.loads(record.getMessage()) for record in logs.records]
        self.assertEqual(
            [(event["session_id"], event["error_category"], event["worker_exit_code"]) for event in events],
            [("returned", "tool_error", None), ("error", "worker_exit", 1),
             ("oversized_stdout", "invalid_worker_output", None), ("oversized", "invalid_worker_output", None),
             ("invalid", "invalid_parameters", None)],
        )

    async def test_unknown_tool_app_fails_startup(self):
        self.configure(apps={"probe": "ffprobe-info", "unknown": "unknown-tool"})
        with self.assertRaisesRegex(RuntimeError, "Tool catalog does not match Runtime apps"):
            entry.create_app()
