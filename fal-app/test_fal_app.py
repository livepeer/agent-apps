"""Unit tests for the pure helpers in fal-app (no network, no fal, no SDK).

Run from this directory with `python -m pytest test_fal_app.py -q`.
"""
import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import pytest

try:
    import fal_client
except ModuleNotFoundError:
    sys.modules["fal_client"] = types.ModuleType("fal_client")

_spec = importlib.util.spec_from_file_location(
    "fal_app", os.path.join(os.path.dirname(__file__), "app.py")
)
fal_app = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fal_app)


def test_build_input_maps_params_and_drops_control_keys():
    out = fal_app.build_input({"model_id": "fal-ai/flux/dev", "prompt": "a cat", "num_images": 2})
    assert out == {"prompt": "a cat", "num_images": 2}  # model_id dropped


def test_build_input_maps_source_url_to_image_url():
    out = fal_app.build_input(
        {"model_id": "bytedance/seedance-2.0/mini/image-to-video", "prompt": "pan", "source_url": "https://x/y.png"}
    )
    assert out["image_url"] == "https://x/y.png"
    assert "source_url" not in out


def test_extract_url_top_level():
    assert fal_app.extract_url({"url": "https://fal.media/a.mp4"}) == "https://fal.media/a.mp4"


def test_extract_url_images_list():
    assert fal_app.extract_url({"images": [{"url": "https://fal.media/i.png"}]}) == "https://fal.media/i.png"


def test_extract_url_video_dict():
    assert fal_app.extract_url({"video": {"url": "https://fal.media/v.mp4"}}) == "https://fal.media/v.mp4"


def test_extract_url_none_when_absent():
    assert fal_app.extract_url({"nope": 1}) is None


def test_extract_draft_cache_url_from_nested_shape():
    assert (
        fal_app.extract_draft_cache_url({"draft_cache": {"url": "https://fal.media/cache.bin"}})
        == "https://fal.media/cache.bin"
    )


def test_extract_draft_cache_url_flat_shape():
    assert (
        fal_app.extract_draft_cache_url({"draft_cache_url": "https://fal.media/cache.bin"})
        == "https://fal.media/cache.bin"
    )


def test_extract_draft_cache_url_none_for_absent_blank_or_wrong_type():
    assert fal_app.extract_draft_cache_url({}) is None
    assert fal_app.extract_draft_cache_url({"draft_cache_url": "   "}) is None
    assert fal_app.extract_draft_cache_url({"draft_cache_url": 7}) is None
    assert fal_app.extract_draft_cache_url({"draft_cache": {"url": 7}}) is None
    assert fal_app.extract_draft_cache_url("not a dict") is None


def test_build_response_preserves_draft_cache_url_additively():
    out = fal_app.build_response(
        model_id="blackforestlabs/flux-3/text-to-video/draft",
        result={
            "video": {"url": "https://fal.media/out.mp4"},
            "draft_cache": {"url": "https://fal.media/cache.bin"},
        },
    )
    assert out["url"] == "https://fal.media/out.mp4"
    assert out["model_id"] == "blackforestlabs/flux-3/text-to-video/draft"
    assert out["draft_cache_url"] == "https://fal.media/cache.bin"


def test_build_response_omits_draft_cache_url_when_absent():
    """Non-draft caps must not grow a null field the client has to special-case."""
    out = fal_app.build_response(
        model_id="fal-ai/flux/dev", result={"images": [{"url": "https://fal.media/a.png"}]}
    )
    assert out == {"url": "https://fal.media/a.png", "model_id": "fal-ai/flux/dev"}


def test_build_response_still_returns_text_for_text_output_caps():
    """The text branch must survive: ASR / multimodal caps never return a URL.

    Routing everything through build_response is only safe if a text-only result
    keeps producing `{"text": ...}` and a 200 — otherwise every transcription
    call starts 502ing with "no asset url".
    """
    out = fal_app.build_response(
        model_id="fal-ai/wizper", result={"text": "hello world", "chunks": []}
    )
    assert out == {"text": "hello world", "model_id": "fal-ai/wizper"}
    assert fal_app.response_status(out) == 200


def test_build_response_prefers_the_asset_url_over_text():
    """A cap returning both is a media cap; the asset is the deliverable."""
    out = fal_app.build_response(
        model_id="fal-ai/flux/dev",
        result={"images": [{"url": "https://fal.media/a.png"}], "text": "a caption"},
    )
    assert out["url"] == "https://fal.media/a.png"
    assert "text" not in out


def test_build_response_reports_missing_output_with_the_raw_payload():
    """A result with no asset and no text is a real failure, and `raw` is the only clue.

    The fal-side reason (moderation flag, empty output, changed response shape)
    lives in that payload; without it the caller sees "no asset url" and has
    nothing to debug.
    """
    result = {"detail": "content flagged", "seed": 42}
    out = fal_app.build_response(model_id="fal-ai/flux/dev", result=result)
    assert out["error"] == "no asset url in fal result"
    assert out["model_id"] == "fal-ai/flux/dev"
    assert out["raw"] == result
    assert "url" not in out


# Fal can return a placeholder image with `has_nsfw_concepts: [true]`.
_KONTEXT_MODERATED = {
    "images": [{"url": "https://fal.test/assets/black.png", "content_type": "image/jpeg",
                "file_name": None, "file_size": None, "width": 1024, "height": 768}],
    "timings": {}, "seed": 3626495480, "has_nsfw_concepts": [True],
}


def test_build_response_refuses_an_output_the_safety_checker_blacked_out():
    out = fal_app.build_response(model_id="fal-ai/flux-pro/kontext", result=_KONTEXT_MODERATED)
    assert "url" not in out, "a black placeholder must never become the asset"
    assert "outputs" not in out
    assert out["kind"] == "content_policy"
    assert out["retryable"] is False
    assert out["error"].startswith("provider_rejected_input: fal-ai/flux-pro/kontext refused the output")
    # The Agent reads fal's typed entry: loc generated_image means the finished render was refused.
    assert "'loc': ['body', 'generated_image']" in out["error"]
    assert "'type': 'content_policy_violation'" in out["error"]
    # That parser reads the entry around the FIRST match, so no earlier mention may precede it.
    assert out["error"].index("content_policy_violation") > out["error"].index("'loc'")
    assert fal_app.response_status(out) == 422


def test_build_response_keeps_the_images_the_safety_checker_passed():
    result = {
        "url": "https://fal.media/black.png",
        "images": [{"url": "https://fal.media/black.png"}, {"url": "https://fal.media/ok.png"}],
        "image": [{"url": "https://fal.media/black.png"}, {"url": "https://fal.media/ok.png"}],
        "has_nsfw_concepts": [True, False], "seed": 7,
    }
    out = fal_app.build_response(model_id="fal-ai/flux/dev", result=result)
    assert out["url"] == "https://fal.media/ok.png"
    assert out["outputs"] == [{"url": "https://fal.media/ok.png"}]
    assert out["seed"] == 7
    assert fal_app.response_status(out) == 200


def test_build_response_keeps_primary_precedence_for_a_mesh_batch():
    primary = "https://fal.media/primary.glb"
    meshes = [{"url": "https://fal.media/first.glb"}] * 2 + [{"url": "https://fal.media/second.glb"}]
    assert fal_app.build_response("mesh-model", {"url": primary, "model_meshes": meshes}) == {
        "url": primary, "outputs": meshes, "model_id": "mesh-model",
    }


@pytest.mark.parametrize("primary", [None, "https://fal.media/primary.wav"])
def test_build_response_keeps_a_batch_under_a_provider_specific_file_key(primary):
    first = "https://fal.media/first.wav"
    second = "https://fal.media/second.wav"
    assets = [{"url": url, "content_type": "audio/wav"} for url in (first, second)]
    result = {
        "thumbnail": [{"url": "https://fal.media/preview.png", "content_type": "image/png"}] * 2,
        "samples": assets,
        "inputs": [{"url": "https://fal.media/source.wav", "content_type": "audio/wav"}] * 2,
    }
    if primary:
        result["url"] = primary
    assert fal_app.build_response("audio-model", result) == {
        "url": primary or first, "outputs": [{"url": first}, {"url": second}], "model_id": "audio-model",
    }


def test_build_response_ignores_a_clean_or_malformed_nsfw_flag():
    clean = {"images": [{"url": "https://fal.media/a.png"}], "has_nsfw_concepts": [False]}
    assert fal_app.build_response("fal-ai/flux/dev", clean)["url"] == "https://fal.media/a.png"
    # A flag that does not line up with the images is not evidence: keep today's behaviour.
    odd = {"images": [{"url": "https://fal.media/a.png"}], "has_nsfw_concepts": "yes"}
    assert fal_app.build_response("fal-ai/flux/dev", odd)["url"] == "https://fal.media/a.png"
    short = {"images": [{"url": "https://fal.media/a.png"}, {"url": "https://fal.media/b.png"}],
             "has_nsfw_concepts": [True]}
    assert fal_app.build_response("fal-ai/flux/dev", short)["url"] == "https://fal.media/a.png"


def test_build_response_handles_a_non_dict_result():
    out = fal_app.build_response(model_id="fal-ai/flux/dev", result=None)
    assert out["error"] == "no asset url in fal result"
    assert out["raw"] is None


def test_response_status_maps_error_to_502_and_success_to_200():
    """Pins the handler's status choice, isolated from aiohttp.

    An outputless result must not come back 200 with an `error` body: every
    client treats 200 as success, so the run gets billed and the failure stays
    invisible until someone opens the asset.
    """
    assert fal_app.response_status({"url": "https://fal.media/a.png", "model_id": "m"}) == 200
    assert fal_app.response_status({"text": "hi", "model_id": "m"}) == 200
    assert fal_app.response_status({"error": "no asset url in fal result", "model_id": "m"}) == 502


# ── per-model app registration (one cap per app, so each carries its own price) ──

@pytest.mark.parametrize("required", [False, True])
def test_catalog_loads_active_models(required):
    app = fal_app
    cat = app._load_models(app._MODELS_DEFAULT, required=required)
    assert len(cat) > 100, "the committed catalog should carry the full fal set"
    assert all(model.get("model_id") and model.get("capacity", 1) > 0 for model in cat.values())
    # The fleet runs the catalogue's unpriced models (LoRA trainers, ASR) off-chain at $0, as simple-infra did
    # (LPA-850 keeps one models.json for both). The Control Center definitions omit them (runtime-app/generate.py).
    unpriced = json.loads((Path(__file__).resolve().parent.parent / "prices" / "inputs" / "catalogue-prices.json")
                          .read_text())["unpriced"]
    assert all(model.get("price", 0) > 0 for name, model in cat.items() if name not in unpriced)


def test_app_ids_match_what_the_sdk_builds():
    """storyboard/fal-<cap> is what lr_offerings.fal_app_for() constructs SDK-side.

    If these ever diverge, discovery still lists the runners and the SDK simply
    never selects them — the silent-unreachable failure that kept the whole LR
    plane dark, so it is asserted rather than assumed.
    """
    app = fal_app
    assert app.APP_PREFIX + "flux-dev" == "storyboard/fal-flux-dev"


def test_missing_or_malformed_catalog_falls_back_to_the_shared_app():
    """Absence must NOT unregister every capability at once."""
    app = fal_app
    assert app._load_models("/nonexistent/models.json") == {}
    assert app._load_models("/dev/null") == {}


@pytest.mark.parametrize("contents", [
    None,
    "",
    "{}",
    '{"models":{"a":{"model_id":"some/model"},"b":{"model_id":""}}}',
    '{"models":{"a":{"model_id":"some/model","price":-1}}}',
    '{"models":{"a":{"model_id":"some/model","capacity":0}}}',
])
def test_explicit_catalog_failure_stops_startup(tmp_path, monkeypatch, contents):
    app = fal_app
    path = tmp_path / "models.json"
    if contents is not None:
        path.write_text(contents)
    monkeypatch.setenv("LR_MODELS_FILE", str(path))
    monkeypatch.setenv("ORCH_SECRET", "test-registration-secret")
    monkeypatch.setattr(sys, "argv", ["app.py"])
    with pytest.raises(SystemExit, match="Invalid model catalog"):
        app.main()


def test_startup_requires_a_registration_secret(monkeypatch):
    app = fal_app
    monkeypatch.delenv("ORCH_SECRET", raising=False)
    monkeypatch.setattr(sys, "argv", ["app.py"])
    with pytest.raises(SystemExit, match="2"):
        app._parse_args()


def test_prices_are_per_model_not_shared():
    app = fal_app
    cat = app._load_models(str(app._MODELS_DEFAULT))
    priced = {k: v["price"] for k, v in cat.items() if "price" in v}
    assert len(priced) > 100
    assert all(price > 0 for price in priced.values())
    assert len(set(priced.values())) > 10, "a single shared price defeats the point"


def test_dockerfile_ships_the_catalog():
    """The image must contain the bundled catalog to offer per-model apps."""
    import pathlib
    here = pathlib.Path(__file__).parent
    df = (here / "Dockerfile").read_text()
    assert "COPY fal-app/models.json" in df, "models.json must be COPY'd or per-model apps silently vanish"
    assert (here / "models.json").exists()


def test_build_input_defaults_are_unchanged_without_meta():
    """The 170 models that declare no input shape must behave exactly as before."""
    out = fal_app.build_input(
        {"model_id": "fal-ai/flux/schnell", "prompt": "pan", "source_url": "https://x/y.png"}, {}
    )
    assert out["image_url"] == "https://x/y.png"
    assert "image_urls" not in out


def test_build_input_honours_a_declared_source_key_and_list_shape():
    """openai/gpt-image-2/edit rejects image_url outright:

        {'loc': ['body', 'image_urls'], 'msg': 'Field required'}

    so the catalog entry declares the name AND that it is a list. Getting this
    wrong is a 502 at call time, which registration cannot catch.
    """
    out = fal_app.build_input(
        {"model_id": "openai/gpt-image-2/edit", "prompt": "tint", "source_url": "https://x/y.png"},
        {"source_key": "image_urls", "source_is_list": True},
    )
    assert out["image_urls"] == ["https://x/y.png"]
    assert "image_url" not in out
    assert "source_url" not in out


def test_build_input_source_key_without_list_stays_scalar():
    out = fal_app.build_input(
        {"prompt": "x", "source_url": "https://x/y.png"}, {"source_key": "video_url"}
    )
    assert out["video_url"] == "https://x/y.png"


def test_gpt_image_edit_is_catalogued_with_its_list_input_shape():
    """Regression: gpt-image-edit was one of three capabilities the retired transport served that
    the LR catalog dropped, because it was assumed to need a non-fal provider.
    fal hosts it under the vendor namespace, like decart/ and mirage-api/."""
    app = fal_app
    cat = app._load_models(str(app._MODELS_DEFAULT))
    entry = cat.get("gpt-image-edit")
    assert entry, "gpt-image-edit must be in the catalog"
    assert entry["model_id"] == "openai/gpt-image-2/edit"
    assert entry["source_key"] == "image_urls"
    assert entry["source_is_list"] is True


def test_build_input_applies_extra_args_last_so_they_win():
    """extra_args carry the capability's IDENTITY, not caller-tunable options.

    gemini-text is fal-ai/any-llm pinned to google/gemini-2.5-flash. If a
    caller's payload could override `model`, the request would bill a different
    model than the capability advertises — so extra_args are applied last.
    """
    out = fal_app.build_input(
        {"prompt": "hi", "model": "someone-elses-model"},
        {"extra_args": {"model": "google/gemini-2.5-flash"}},
    )
    assert out["model"] == "google/gemini-2.5-flash"
    assert out["prompt"] == "hi"


def test_build_input_without_extra_args_is_unchanged():
    out = fal_app.build_input({"prompt": "hi"}, {})
    assert out == {"prompt": "hi"}


def test_gemini_capabilities_are_catalogued_via_fal():
    """gemini-image and gemini-text were the last two capabilities the retired transport served
    that the LR catalog had no route for. Both are reachable through fal, so
    they need no separate runner and no Google credential — which matters
    because both project Gemini keys are quota-exhausted free-tier keys."""
    app = fal_app
    cat = app._load_models(str(app._MODELS_DEFAULT))

    # LPA-855 M4: gemini-image (Nano Banana 1) is retired for nano-banana: capacity 0, so it is not served.
    assert "gemini-image" not in cat and cat.get("nano-banana")

    txt = cat.get("gemini-text")
    assert txt and txt["model_id"] == "fal-ai/any-llm"
    assert txt["extra_args"]["model"] == "google/gemini-2.5-flash"


def test_catalog_reaches_parity_with_what_the_retired_transport_served():
    """173 is the count in the committed export. Dropping below it means a
    capability the network used to serve has become unroutable — the failure
    that produced the gemini-image 502. A cap retired on purpose (caps.json
    status "retired", naming its replacement; LPA-855) is not served and
    does not count as a regression."""
    app = fal_app
    cat = app._load_models(str(app._MODELS_DEFAULT))
    caps = json.loads((Path(__file__).resolve().parent.parent / "caps.json").read_text())["caps"]
    retired = {name for name, row in caps.items() if row["status"] == "retired"}
    assert not retired & set(cat), "a retired cap is still served"
    assert len(cat) + len(retired) >= 173, f"catalog regressed to {len(cat)} models (+{len(retired)} retired)"


def test_default_args_are_overridable_by_the_caller():
    """default_args fill a required field; they must NOT win over the payload.

    fal-ai/minimax-music/v2 rejects any request without `lyrics_prompt`, but a
    caller asking for sung lyrics has to be able to supply their own.
    """
    out = fal_app.build_input(
        {"prompt": "a song", "lyrics_prompt": "hello world"},
        {"default_args": {"lyrics_prompt": "[instrumental]"}},
    )
    assert out["lyrics_prompt"] == "hello world"


def test_default_args_apply_when_the_caller_omits_them():
    out = fal_app.build_input(
        {"prompt": "a song"}, {"default_args": {"lyrics_prompt": "[instrumental]"}}
    )
    assert out["lyrics_prompt"] == "[instrumental]"


def test_extra_args_still_beat_default_args_and_payload():
    """Precedence, end to end: default_args < payload < extra_args."""
    out = fal_app.build_input(
        {"model": "caller", "lyrics_prompt": "caller"},
        {"default_args": {"lyrics_prompt": "dflt", "model": "dflt"},
         "extra_args": {"model": "identity"}},
    )
    assert out["model"] == "identity"        # extra_args win
    assert out["lyrics_prompt"] == "caller"  # payload beats default_args


def test_music_declares_the_lyrics_prompt_default():
    """Regression: `music` accepted the job then failed at the provider in 0.2s with
    {'loc': ['body','lyrics_prompt'], 'msg': 'Field required'} — surfacing to users as
    a job stuck 'in flight' for minutes rather than a validation error."""
    app = fal_app
    cat = app._load_models(str(app._MODELS_DEFAULT))
    assert cat["music"]["default_args"]["lyrics_prompt"]


def test_build_response_passes_through_token_usage():
    """Per-token caps are billed on input PLUS generated tokens.

    The generated count cannot be known before dispatch, so the caller's cost
    estimate has to assume the endpoint's `max_tokens` ceiling — an upper bound
    that over-quotes a short answer by ~50x. fal reports the real numbers and
    this runner used to drop them, which is why spend could only ever reconcile
    to a ceiling.
    """
    out = fal_app.build_response(
        "nvidia/nemotron-3-nano-omni/vision",
        {"output": "Apple", "usage": {"input_tokens": 412, "output_tokens": 3}},
    )
    assert out["text"] == "Apple"
    assert out["usage"] == {"input_tokens": 412, "output_tokens": 3}


def test_build_response_passes_through_usage_on_media_results_too():
    out = fal_app.build_response(
        "some/model",
        {"url": "https://example.test/a.png", "usage": {"input_tokens": 10, "output_tokens": 0}},
    )
    assert out["url"] == "https://example.test/a.png"
    assert out["usage"] == {"input_tokens": 10, "output_tokens": 0}


def test_build_response_omits_usage_when_the_provider_sends_none():
    """Additive: a capability that reports no usage keeps its exact old body.

    This is the property that makes the change safe to ship to all 176 apps at
    once — nothing grows a null field, so no consumer sees a new shape.
    """
    assert "usage" not in fal_app.build_response("m", {"output": "hi"})
    assert "usage" not in fal_app.build_response("m", {"url": "https://example.test/a.png"})


def test_build_response_ignores_a_malformed_usage_object():
    """Only integer counts are forwarded; a string or a null must not be."""
    assert "usage" not in fal_app.build_response("m", {"output": "hi", "usage": "lots"})
    assert "usage" not in fal_app.build_response(
        "m", {"output": "hi", "usage": {"input_tokens": None, "output_tokens": None}}
    )
    # A partial object still carries the count it does have.
    out = fal_app.build_response("m", {"output": "hi", "usage": {"output_tokens": 7}})
    assert out["usage"] == {"output_tokens": 7}


# ── LoRA trainer outputs (2026-09-25) ────────────────────────────────────────
# Synthetic training result with weights and configuration files.
_FLUX_TRAINER_RESULT = {
    "diffusers_lora_file": {
        "url": "https://fal.test/assets/x_pytorch_lora_weights.safetensors",
        "content_type": "application/octet-stream",
        "file_name": "pytorch_lora_weights.safetensors",
        "file_size": 130958064,
    },
    "config_file": {
        "url": "https://fal.test/assets/x_config.json",
        "content_type": "application/octet-stream",
        "file_name": "config.json",
        "file_size": 707,
    },
    "debug_preprocessed_output": None,
}


def test_flux_trainer_result_is_a_success_with_weights_url():
    out = fal_app.build_response("fal-ai/flux-lora-fast-training", _FLUX_TRAINER_RESULT)
    assert "error" not in out
    assert out["url"].endswith("pytorch_lora_weights.safetensors")
    assert out["raw"]["config_file"]["url"].endswith("config.json")
    assert fal_app.response_status(out) == 200


def test_wan_trainer_lora_file_is_recognised():
    out = fal_app.build_response(
        "fal-ai/wan-22-trainer", {"lora_file": {"url": "https://fal.test/assets/w.safetensors"}}
    )
    assert out["url"] == "https://fal.test/assets/w.safetensors"
    assert fal_app.response_status(out) == 200


def test_media_results_keep_their_exact_shape():
    out = fal_app.build_response("fal-ai/flux/schnell", {"images": [{"url": "https://fal.test/i.jpg"}]})
    assert out == {"url": "https://fal.test/i.jpg", "model_id": "fal-ai/flux/schnell"}


def test_build_response_forwards_the_providers_seed():
    """A pinned seed is only provable by the provider's echo; fal reports it top-level."""
    out = fal_app.build_response(
        "fal-ai/bernini-r/text-to-video",
        {"video": {"url": "https://example.test/a.mp4"}, "seed": 42},
    )
    assert out["url"] == "https://example.test/a.mp4"
    assert out["seed"] == 42


def test_build_response_forwards_seed_zero():
    """0 is a valid seed; a truthiness check would drop it."""
    out = fal_app.build_response("m", {"url": "https://example.test/a.png", "seed": 0})
    assert out["seed"] == 0


def test_build_response_omits_seed_when_absent_or_not_an_int():
    """Additive: no seed (or a non-int / bool one) keeps the exact old body."""
    assert "seed" not in fal_app.build_response("m", {"url": "https://example.test/a.png"})
    assert "seed" not in fal_app.build_response("m", {"url": "https://example.test/a.png", "seed": "42"})
    assert "seed" not in fal_app.build_response("m", {"url": "https://example.test/a.png", "seed": True})
    assert "seed" not in fal_app.build_response("m", {"url": "https://example.test/a.png", "seed": None})


class _FalHTTPErr(Exception):
    def __init__(self, status_code, headers):
        super().__init__("err")
        self.status_code = status_code
        self.response_headers = headers


def test_start_timeout_is_recognised_only_from_fals_timeout_504():
    """fal marks a caller-set start-timeout refusal with X-Fal-Request-Timeout-Type."""
    assert fal_app.is_start_timeout(_FalHTTPErr(504, {"X-Fal-Request-Timeout-Type": "user"}))
    assert fal_app.is_start_timeout(_FalHTTPErr(504, {"x-fal-request-timeout-type": "user"}))
    # A bare 504 (ingress blip) or any other status is NOT a start timeout.
    assert not fal_app.is_start_timeout(_FalHTTPErr(504, {}))
    assert not fal_app.is_start_timeout(_FalHTTPErr(502, {"X-Fal-Request-Timeout-Type": "user"}))
    assert not fal_app.is_start_timeout(ValueError("boom"))


def test_start_timeout_response_is_retryable_and_says_nothing_ran():
    body = fal_app.start_timeout_response("fal-ai/bernini-r/text-to-video")
    assert body["retryable"] is True
    assert body["error"].startswith("provider_queue_timeout:")
    assert "not billed by the provider" in body["error"]
    assert body["model_id"] == "fal-ai/bernini-r/text-to-video"


def test_start_timeout_is_a_sane_default():
    """The refusal must arrive while the caller still listens (the SDK waits
    max(30, req.timeout)+60; storyboard's video budgets are 290-740s)."""
    assert 1 < fal_app.START_TIMEOUT_S <= 300


def test_env_seconds_rejects_bad_values(monkeypatch=None):
    import os
    for bad in ["abc", "0", "1", "-5"]:
        os.environ["LR_FAL_TEST_S"] = bad
        try:
            fal_app._env_seconds("LR_FAL_TEST_S", 240.0, 1.0)
            raise AssertionError(f"{bad!r} accepted")
        except SystemExit:
            pass
    os.environ["LR_FAL_TEST_S"] = ""
    assert fal_app._env_seconds("LR_FAL_TEST_S", 240.0, 1.0) == 240.0
    os.environ["LR_FAL_TEST_S"] = "180"
    assert fal_app._env_seconds("LR_FAL_TEST_S", 240.0, 1.0) == 180.0
    del os.environ["LR_FAL_TEST_S"]


@pytest.mark.parametrize("extra", [
    {},
    {"samples": [None, {"url": "https://fal.media/sample.wav", "content_type": "audio/wav"}]},
], ids=["transcript", "transcript_with_file_list"])
def test_build_response_carries_asr_timings(extra):
    """Timings must survive the text branch, or nothing downstream can cut on time.

    fal's whisper returns `chunks: [{"timestamp": [s, e], "text": ...}]` beside
    the flat transcript, and `chunk_level` defaults to "segment" — so they
    arrive whether or not a caller asks for them. The text branch used to build
    a fresh dict holding only `text` and `model_id`, which dropped them.

    Measured from the agent side 2026-10-02: a 14s speech clip transcribed
    correctly through BOTH `wizper` and `whisper-word` and came back with zero
    cues, an empty SRT and no warning. Filler removal, pause tightening, synced
    captions and clip boundaries all need these timings.
    """
    chunks = [
        {"timestamp": [0.0, 1.2], "text": "So"},
        {"timestamp": [1.2, 2.4], "text": "today"},
    ]
    out = fal_app.build_response(
        model_id="fal-ai/whisper", result={"text": "So today", "chunks": chunks, **extra}
    )
    assert out == {"text": "So today", "chunks": chunks, "model_id": "fal-ai/whisper"}
    assert fal_app.response_status(out) == 200


def test_build_response_omits_empty_chunks():
    """An empty list is not timing data; carrying it would imply timings exist."""
    out = fal_app.build_response(
        model_id="fal-ai/wizper", result={"text": "hello", "chunks": []}
    )
    assert "chunks" not in out


def test_build_response_tolerates_a_non_list_chunks_field():
    """A provider that changes shape must not take the transcript down with it."""
    for bad in ("nope", {"a": 1}, 7, None):
        out = fal_app.build_response(
            model_id="fal-ai/whisper", result={"text": "hello", "chunks": bad}
        )
        assert out["text"] == "hello"
        assert "chunks" not in out


def test_asset_caps_are_unaffected_by_the_timing_passthrough():
    """The media branch returns before the text branch; this must stay true."""
    out = fal_app.build_response(
        model_id="fal-ai/flux/dev",
        result={"images": [{"url": "https://fal.media/a.png"}], "chunks": [{"x": 1}]},
    )
    assert out.get("url") == "https://fal.media/a.png"
    assert "chunks" not in out


# --- agent-fleet additions: LR_PRICE_OVERRIDE -------------------------------------------


def test_price_override_unset_keeps_the_catalog_price(monkeypatch):
    monkeypatch.delenv("LR_PRICE_OVERRIDE", raising=False)
    override = fal_app.price_override()
    assert override is None
    assert fal_app.effective_price({"price": 0.25}, 1.0, override) == 0.25
    assert fal_app.effective_price({}, 1.0, override) == 1.0


@pytest.mark.parametrize("raw", ["", "   "])
def test_price_override_empty_means_unset(monkeypatch, raw):
    monkeypatch.setenv("LR_PRICE_OVERRIDE", raw)
    assert fal_app.price_override() is None


def test_price_override_zero_wins_over_every_catalog_price(monkeypatch):
    monkeypatch.setenv("LR_PRICE_OVERRIDE", "0")
    override = fal_app.price_override()
    assert override == 0.0  # zero is a real price, not "unset"
    assert fal_app.effective_price({"price": 0.25}, 1.0, override) == 0.0
    assert fal_app.effective_price({}, 1.0, override) == 0.0


@pytest.mark.parametrize("raw", ["abc", "-1", "inf", "nan"])
def test_price_override_rejects_bad_values_loudly(monkeypatch, raw):
    monkeypatch.setenv("LR_PRICE_OVERRIDE", raw)
    with pytest.raises(SystemExit):
        fal_app.price_override()


# --- agent-fleet additions: retrying refused registrations --------------------------------
import asyncio  # noqa: E402


class _StopTest(Exception):
    """Raised by a test's sleep stub so a broken retry loop cannot run forever."""


def _bounded_sleep(limit, record):
    async def sleep(seconds):
        record.append(seconds)
        if len(record) > limit:
            raise _StopTest("retry loop did not finish in time")

    return sleep


def test_register_missing_does_nothing_when_nothing_is_missing():
    slept = []

    async def run():
        await fal_app.register_missing({}, lambda n, m: None, [], sleep=_bounded_sleep(3, slept))

    asyncio.run(run())
    assert slept == []


def test_register_missing_retries_until_every_app_is_registered():
    attempts = {}
    slept = []

    async def register_one(name, meta):
        attempts[name] = attempts.get(name, 0) + 1
        if attempts[name] < 3:  # refused twice, as while stale entries still count
            raise RuntimeError("runner capacity reached")
        return f"handle-{name}"

    pending = {"a": {}, "b": {}}
    registrations = []
    asyncio.run(
        fal_app.register_missing(
            pending, register_one, registrations, delay=30.0, sleep=_bounded_sleep(10, slept)
        )
    )
    assert pending == {}
    assert sorted(registrations) == ["handle-a", "handle-b"]
    assert attempts == {"a": 3, "b": 3}
    assert slept == [30.0, 30.0, 30.0]  # one pause before each round


def test_register_missing_only_retries_the_apps_still_missing():
    calls = []

    async def register_one(name, meta):
        calls.append(name)
        if name == "slow" and calls.count("slow") < 2:
            raise RuntimeError("busy")
        return name

    pending = {"fast": {}, "slow": {}}
    asyncio.run(fal_app.register_missing(pending, register_one, [], sleep=_bounded_sleep(5, [])))
    assert calls == ["fast", "slow", "slow"]


def test_register_missing_keeps_trying_while_the_orchestrator_refuses():
    slept = []

    async def always_refused(name, meta):
        raise RuntimeError("runner capacity reached")

    pending = {"a": {}}
    with pytest.raises(_StopTest):
        asyncio.run(
            fal_app.register_missing(pending, always_refused, [], sleep=_bounded_sleep(4, slept))
        )
    assert pending == {"a": {}}  # never dropped
    assert len(slept) == 5


def test_register_missing_bounds_concurrency():
    running = 0
    peak = 0

    async def register_one(name, meta):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        running -= 1
        return name

    pending = {f"app-{i}": {} for i in range(40)}
    asyncio.run(
        fal_app.register_missing(
            pending, register_one, [], concurrency=8, sleep=_bounded_sleep(3, [])
        )
    )
    assert pending == {} and 1 < peak <= 8


def test_register_missing_can_be_cancelled_while_waiting():
    async def run():
        task = asyncio.create_task(fal_app.register_missing({"a": {}}, lambda n, m: None, []))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())


def test_retry_delay_matches_the_orchestrators_heartbeat_ttl():
    assert fal_app.RETRY_DELAY_S == 30.0


def test_cancel_quietly_stops_a_running_task_and_tolerates_none():
    async def run():
        await fal_app.cancel_quietly(None)
        started = asyncio.Event()

        async def forever():
            started.set()
            await asyncio.sleep(3600)

        task = asyncio.create_task(forever())
        await started.wait()
        await fal_app.cancel_quietly(task)
        assert task.cancelled()
        await fal_app.cancel_quietly(task)  # already finished: still fine

    asyncio.run(run())


def test_capacity_overrides_parse_positive_integers_only():
    assert fal_app.capacity_overrides(None) == {}
    assert fal_app.capacity_overrides("  ") == {}
    assert fal_app.capacity_overrides("not json") == {}
    assert fal_app.capacity_overrides("[1]") == {}
    assert fal_app.capacity_overrides('{"a": 8, "b": 0, "c": "9", "d": true, "e": 1.5}') == {"a": 8}


def test_effective_capacity_prefers_the_stack_over_the_catalog():
    overrides = {"flux-schnell": 12}
    assert fal_app.effective_capacity("flux-schnell", {"capacity": 4}, 2, overrides) == 12
    assert fal_app.effective_capacity("other", {"capacity": 4}, 2, overrides) == 4
    assert fal_app.effective_capacity("other", {}, 2, overrides) == 2
    # The shared (no catalog) registration has no name: never overridden.
    assert fal_app.effective_capacity(None, {}, 2, overrides) == 2
    # Unset: models.json, byte for byte as before.
    assert fal_app.effective_capacity("flux-schnell", {"capacity": 4}, 2, {}) == 4


# LPA-516: meshy v7 i3d/mv3d return the mesh as `model_glb`; 4 finished, billed renders came
# back "no asset url" in 36 h on prod. A new fal output key must never discard a paid result.
def test_extract_url_meshy_model_glb():
    result = {"model_glb": {"url": "https://fal.media/m.glb", "content_type": "model/gltf-binary"},
              "thumbnail": {"url": "https://fal.media/t.png", "content_type": "image/png"}}
    assert fal_app.extract_url(result) == "https://fal.media/m.glb"


def test_extract_url_unknown_file_key_wins_over_thumbnail():
    result = {"thumbnail": {"url": "https://fal.media/t.png", "content_type": "image/png"},
              "new_output": [{"url": "https://fal.media/o.bin", "content_type": "application/octet-stream"}]}
    assert fal_app.extract_url(result) == "https://fal.media/o.bin"


def test_extract_url_thumbnail_only_as_last_resort():
    result = {"thumbnail": {"url": "https://fal.media/t.png", "content_type": "image/png"}, "seed": 3}
    assert fal_app.extract_url(result) == "https://fal.media/t.png"


def test_extract_url_ignores_url_dicts_that_are_not_fal_files():
    assert fal_app.extract_url({"meta": {"url": "https://example.com/docs"}}) is None


class _RejectErr(Exception):
    def __init__(self, detail):
        super().__init__(detail)
        self.status_code = 422
        self.response_headers = {}


def test_rejected_input_kind_splits_content_policy_from_validation():
    """LPA-516: the caller falls back on a content-policy refusal (another provider may take it)
    but must stop on a validation refusal (an invalid voice id fails the same everywhere)."""
    cp = fal_app.rejected_input_response("m", _RejectErr("[{'type': 'content_policy_violation'}]"))
    assert cp["kind"] == "content_policy"
    assert "(content_policy_violation)" in cp["error"]
    bad = fal_app.rejected_input_response("m", _RejectErr("[{'msg': 'invalid voice id'}]"))
    assert bad["kind"] == "validation"
    assert bad["error"].startswith("provider_rejected_input: m refused the input (validation): ")
    assert bad["retryable"] is False


# --- LPA-855 M4: guards on caps whose cost the arguments alone do not bound -------------------------------------

def _guarded(name):
    cat = fal_app.with_variants(fal_app._load_models(str(fal_app._MODELS_DEFAULT)), True)
    return {**cat[name], "price": cat[name]["price"]}


@pytest.mark.parametrize("name,tier", [("nano-banana-3", "1K"), ("nano-banana-3--2k", "2K"),
                                       ("nano-banana-3--4k", "4K"), ("nano-banana-3--8k", "8K"),
                                       ("nano-banana-3-edit--4k", "4K")])
def test_nano_banana_3_runs_at_its_apps_resolution_with_every_lock(name, tier):
    meta = _guarded(name)
    args = fal_app.fal_input({"model_id": meta["model_id"], "prompt": "p", "resolution": "8K"}, meta)
    assert args["resolution"] == tier  # the app's own, never the caller's
    assert args["num_images"] == 1 and args["limit_generations"] is True and args["thinking_level"] == "minimal"
    assert args["enable_web_search"] is False and args["enable_image_search"] is False
    # a caller cannot turn a lock back on
    args = fal_app.fal_input({"model_id": meta["model_id"], "prompt": "p", "thinking_level": "high",
                              "enable_web_search": True}, meta)
    assert args["thinking_level"] == "minimal" and args["enable_web_search"] is False


@pytest.mark.parametrize("payload,ok", [
    ({"prompt": "p"}, True),
    ({"prompt": "p", "num_images": 1}, True),
    ({"prompt": "p", "num_images": 2}, False),
    ({"prompt": "x" * 4000}, True),
    ({"prompt": "x" * 4001}, False),
    ({"prompt": "é" * 2001}, True),  # 4,002 UTF-8 bytes but 2,001 characters: the guard counts characters
    ({"prompt": "字" * 4000}, True),
    ({"prompt": "é" * 4001}, False),
    ({"prompt": "x" * 3000, "system_prompt": "y" * 1001}, False),
    ({"prompt": "p", "video_url": "https://v"}, False),
    ({"prompt": "p", "pdf_url": "https://d"}, False),
    ({"prompt": "p", "image_urls": ["a", "b", "c", "d"]}, True),
    ({"prompt": "p", "image_urls": ["a", "b", "c"], "mask_url": "m"}, True),
    ({"prompt": "p", "image_urls": ["a", "b", "c", "d"], "mask_url": "m"}, False),
    ({"prompt": "p", "image_urls": ["a", "b", "c", "d", "e"]}, False),
])
def test_nano_banana_3_edit_refuses_what_its_price_does_not_cover(payload, ok):
    meta = _guarded("nano-banana-3-edit")
    refusal = fal_app.guard_refusal(meta, {"model_id": meta["model_id"], **payload})
    assert (refusal is None) == ok, refusal
    if refusal:
        assert refusal["code"] == "guard_refused"


def _schema_accepts(schema: dict, payload: dict) -> bool:
    """The keywords build_schemas.apply_guard writes (enum, type string, maxLength in characters, maxItems), checked
    the way a JSON Schema validator checks them. Empty values are skipped, as the Agent skips them."""
    props = schema["properties"]
    for name, value in payload.items():
        prop = props.get(name)
        if prop is None or value in (None, "", []):
            continue
        if "enum" in prop and not any(value == e and isinstance(value, bool) == isinstance(e, bool) for e in prop["enum"]):
            return False
        if prop.get("type") == "string" and not isinstance(value, str):
            return False
        if prop.get("type") == "integer" and (isinstance(value, bool) or not isinstance(value, (int, float))
                                              or value != int(value)):
            return False
        if isinstance(value, str) and len(value) > prop.get("maxLength", len(value)):
            return False
        if isinstance(value, list) and len(value) > prop.get("maxItems", len(value)):
            return False
    return True


_GUARD_PROBES = [
    {"prompt": "p"}, {"prompt": "x" * 4000}, {"prompt": "x" * 4001}, {"prompt": "é" * 2310},  # S38c: 4,620 bytes
    {"prompt": "字" * 4000}, {"prompt": "字" * 4001}, {"prompt": "😀" * 4000},
    {"prompt": "x" * 3999, "system_prompt": "y"}, {"prompt": "p", "system_prompt": ""},
    {"prompt": "p", "num_images": 1}, {"prompt": "p", "num_images": 2}, {"prompt": "p", "num_images": 0},
    {"prompt": "p", "num_images": 1.0}, {"prompt": "p", "num_images": True}, {"prompt": "p", "num_images": "1"},
    {"prompt": 123}, {"prompt": ["x" * 5000]},
    {"prompt": "p", "video_url": "https://v"}, {"prompt": "p", "pdf_url": "https://d"}, {"prompt": "p", "pdf_url": ""},
    {"prompt": "p", "video_url": ["https://v"]},
    {"prompt": "p", "image_urls": ["a", "b", "c", "d"]}, {"prompt": "p", "image_urls": ["a", "b", "c", "d", "e"]},
    {"prompt": "p", "image_urls": ["a", "b", "c"], "mask_url": "m"}, {"prompt": "p", "mask_url": ""},
    {"prompt": "p", "reference_video_urls": []}, {"prompt": "p", "reference_video_urls": ["https://r.mp4"]},
]


def test_every_guarded_cap_schema_refuses_what_its_guard_refuses():
    """LPA-850 S38c: a request schemas.json accepts is never refused by the guard after payment. The schema may be
    stricter (it cannot express a limit on two parameters together), never looser."""
    schemas = json.loads((Path(__file__).resolve().parent.parent / "prices" / "schemas.json").read_text())["caps"]
    cat = fal_app._load_models(str(fal_app._MODELS_DEFAULT))
    guarded = sorted(cap for cap, meta in cat.items() if fal_app._guard(meta) and "variant" not in meta)
    assert guarded == ["happywan-edit", "happywan-extend", "happywan-ref2v", "nano-banana-3", "nano-banana-3-edit"]
    for cap in guarded:
        meta, schema = cat[cap], schemas[cap]["input_schema"]
        for probe in _GUARD_PROBES:
            payload = {"model_id": meta["model_id"], **probe}
            if cap.startswith("happywan") and "video_url" not in probe:
                payload["source_url"] = "https://v.mp4"
            if _schema_accepts(schema, probe):
                assert fal_app.guard_refusal(meta, payload) is None, (cap, probe)
    # the S38c prompt (4,620 bytes, above the old 4,000-byte guard) is within the 4,000-character limit, and a
    # 4,001-character prompt is refused by the schema, before any charge
    nb3 = schemas["nano-banana-3"]["input_schema"]["properties"]
    assert nb3["prompt"]["maxLength"] == 4000 and nb3["system_prompt"]["maxLength"] == 0


@pytest.mark.parametrize("cap", ["happywan-edit", "happywan-extend", "happywan-ref2v"])
def test_happywan_refuses_extra_reference_videos_the_price_does_not_cover(cap):
    meta = _guarded(cap)
    base = {"model_id": meta["model_id"], "prompt": "p", "source_url": "https://v.mp4"}
    assert fal_app.guard_refusal(meta, base) is None
    assert fal_app.guard_refusal(meta, {**base, "reference_video_urls": ["https://r.mp4"]})["code"] == "guard_refused"


def test_source_url_reaches_the_parameter_each_new_cap_reads():
    cat = fal_app._load_models(str(fal_app._MODELS_DEFAULT))
    for cap, key in (("happywan-edit", "video_url"), ("happywan-extend", "video_url"),
                     ("happywan-i2v", "start_image_url"), ("kling-45-i2v", "start_image_url")):
        args = fal_app.build_input({"model_id": cat[cap]["model_id"], "prompt": "p", "source_url": "u"}, cat[cap])
        assert args[key] == "u", cap
    args = fal_app.build_input({"model_id": "m", "prompt": "p", "source_url": "u"}, cat["nano-banana-3-edit"])
    assert args["image_urls"] == ["u"]


def test_the_per_job_cost_line_alerts_above_eight_tenths_of_the_price(caplog):
    meta = _guarded("nano-banana-3")  # $0.065
    guard = meta["guard"]
    # 1,000 input + 1,000 text + 1,000 image tokens: $0.001764 + $0.008823 + $0.035294
    usage = {"input_tokens": 1000, "output_text_tokens": 1000, "output_image_tokens": 1000, "output_tokens": 2000}
    assert fal_app.guarded_cost(guard, {"usage": usage}) == pytest.approx(0.045881)
    assert fal_app.guarded_cost(guard, {"cost_usd": 0.07}) == 0.07
    assert fal_app.guarded_cost(guard, {"images": [{}]}) is None
    caplog.set_level("INFO")
    fal_app.log_guarded_job(meta, "m", "r1", {"images": [{"url": "u"}], "usage": usage})
    assert '"event": "fal_job_cost"' in caplog.text and "fal_cost_alert" not in caplog.text
    fal_app.log_guarded_job(meta, "m", "r2", {"images": [{"url": "u"}], "cost_usd": 0.06})
    assert "fal_cost_alert" in caplog.text
    fal_app.log_guarded_job(meta, "m", "r3", {"images": [{"url": "u"}, {"url": "v"}], "cost_usd": 0.01})
    assert "fal_guard_output_count" in caplog.text
    fal_app.log_guarded_job(meta, "m", "r4", {"images": [{"url": "u"}]})
    assert "fal_job_cost_unknown" in caplog.text


def test_an_unguarded_cap_is_untouched():
    cat = fal_app._load_models(str(fal_app._MODELS_DEFAULT))
    meta = cat["flux-dev"]
    payload = {"model_id": meta["model_id"], "prompt": "p", "num_images": 3}
    assert fal_app.guard_refusal(meta, payload) is None
    assert fal_app.fal_input(payload, meta) == fal_app.build_input(payload, meta)


class _SlowHandle:
    """A fal request that outlives the client deadline, then finishes."""
    request_id = "req-1"

    def __init__(self):
        self.gets = 0

    async def iter_events(self, **_):
        await asyncio.sleep(10)
        yield None

    async def get(self, **_):
        self.gets += 1
        await asyncio.sleep(0.02)
        return {"images": [{"url": "https://fal.test/x.png"}], "cost_usd": 0.01}


@pytest.mark.parametrize("guarded", [True, False])
def test_after_the_client_deadline_a_guarded_job_polls_the_same_request(monkeypatch, guarded):
    handle, submits = _SlowHandle(), []

    async def submit(*args, **kwargs):
        submits.append(args)
        return handle

    monkeypatch.setattr(fal_app.fal_client, "submit_async", submit, raising=False)
    monkeypatch.setattr(fal_app, "CLIENT_TIMEOUT_S", 0.05)
    meta = _guarded("nano-banana-3") if guarded else {"model_id": "m"}
    job = fal_app.FalJob("s", meta)
    result = asyncio.run(job.run({"model_id": meta["model_id"], "prompt": "p"}, lambda _: None))
    assert len(submits) == 1  # never resubmitted
    if guarded:
        assert result.status == 200 and handle.gets == 1
    else:
        assert result.status == 502 and handle.gets == 0
