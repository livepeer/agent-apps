"""LPA-819 v5 scorecard row R2: a job size fal refuses has no price.

Run 3 (2026-12-16) found 63 offered /quote items above the host-pay bound, all below fal's minimum job size: e.g.
veo-t2v 720p "1s" (cost $0.15, routed to the $0.60 4 s app) and wan-22-t2v-lora 10 frames (cost $0.0625, the
$0.13125 app). fal does not run them: its schema lists only some lengths (duration enums) or a smallest num_frames, and
refuses any other value (a validation error, nothing billed). So the cost function refuses them too
(size_variants.fal_refusal: size_below_min, size_not_accepted), with and without our limits: sdk-service refuses them
at /quote and at dispatch before payment, and fal-app's price guard before fal. The published schema states the frame
minimum, so the Agent refuses fewer frames at plan time (as it already refuses a length outside a duration enum)."""

from __future__ import annotations

import json
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build_rates as br  # noqa: E402
import size_variants as sv  # noqa: E402

MODELS = json.loads((HERE.parent / "fal-app" / "models.json").read_text())["models"]
SDK = json.loads((HERE / "size_variants.json").read_text())["models"]
SCHEMAS = json.loads((HERE / "schemas.json").read_text())["caps"]
FAL = json.loads((HERE / "inputs" / "fal-input-schemas.json").read_text())["caps"]
SIZED = {cap: e for cap, e in MODELS.items() if isinstance(e.get("size"), dict) and "rule" in e["size"]}

# The 63 run-3 items above the bound (r2-min-check.txt), as (cap, params): every one below fal's minimum.
R2_ITEMS = [
    *[(cap, {"duration": "1"}) for cap in (
        "kling-o3-i2v", "kling-o3-ref2v", "kling-o3-t2v", "kling-v3-turbo-i2v", "kling-v3-turbo-pro-i2v",
        "kling-v3-turbo-pro-t2v", "kling-v3-turbo-t2v", "seedance-mini-i2v", "seedance-mini-ref2v",
        "seedance-mini-t2v")],
    *[(cap, {"duration": "1", "resolution": r}) for cap in ("seedance-25-i2v", "seedance-25-ref2v", "seedance-25-t2v")
      for r in ("480p", "720p")],
    *[(cap, {"duration": "1s", "resolution": r}) for cap in ("veo-i2v", "veo-t2v", "veo-transition")
      for r in ("720p", "1080p", "4k")],
    *[(cap, {"duration": "1s"}) for cap in ("ray-32-i2v", "ray-32-t2v")],
    *[(cap, {"duration": 1}) for cap in (
        "flux-3-draft-extend", "flux-3-draft-i2v", "flux-3-draft-keyframes", "flux-3-draft-t2v",
        "flux-3-draft-transition")],
    *[(cap, {"duration": 1, "resolution": r}) for cap in (
        "flux-3-extend", "flux-3-i2v", "flux-3-keyframes", "flux-3-t2v", "flux-3-transition") for r in ("720p", "1080p")],
    *[(cap, {"num_frames": n}) for cap in (
        "ltx-q-extend", "ltx-q-hdr", "ltx-q-i2v", "ltx-q-ingredient", "ltx-q-ref2v", "ltx-q-t2v") for n in (1, 7)],
    *[(cap, {"num_frames": n}) for cap in ("wan-22-i2v-lora", "wan-22-t2v-lora") for n in (1, 5, 10, 11)],
    ("cosmos-3-i2v", {"num_frames": 1}),
]
# The 21 of them the Agent planned on run 3 (it refused the other 42 against the duration enum).
AGENT_PLANNED = [(cap, p) for cap, p in R2_ITEMS if "num_frames" in p]


def _cost(cap: str, params: dict, entry: dict | None = None, limits: bool = False):
    """sdk-service's reading of a request (_size_cost): fal_arguments, defaults, request_cost without our limits."""
    e = entry or SDK[cap]
    meta = {k: e.get(k) for k in ("default_args", "extra_args", "source_key", "source_is_list")}
    args = sv.inject_defaults(e["size"], sv.fal_arguments(meta, params))
    return sv.request_cost(e["size"], args, limits=limits)


def test_the_run3_list_is_the_63_items():
    assert len(R2_ITEMS) == 63 and len(AGENT_PLANNED) == 21
    assert len({(cap, json.dumps(p, sort_keys=True)) for cap, p in R2_ITEMS}) == 63


@pytest.mark.parametrize("cap,params", R2_ITEMS, ids=[f"{c}-{json.dumps(p, sort_keys=True)}" for c, p in R2_ITEMS])
def test_every_run3_breach_is_refused_before_payment(cap, params):
    for limits in (False, True):
        cost, _, reason = _cost(cap, params, limits=limits)
        assert (cost, reason) == (None, sv.BELOW_MIN), (cap, params, limits, cost, reason)
    # fal-app reads the same block from models.json (its price guard prices without limits).
    assert _cost(cap, params, MODELS[cap])[2] == sv.BELOW_MIN
    # No bound to fall back on: sdk-service's non-strict /quote answers invalid_params for it.
    e = SDK[cap]
    meta = {k: e.get(k) for k in ("default_args", "extra_args", "source_key", "source_is_list")}
    assert sv.bound_cost(e["size"], sv.inject_defaults(e["size"], sv.fal_arguments(meta, params))) is None


def test_the_rules_carry_fals_own_limits():
    for cap in ("veo-t2v", "veo-i2v", "veo-transition"):
        assert SIZED[cap]["size"]["rule"]["fal_values"] == [4.0, 6.0, 8.0]
    assert SIZED["ray-32-t2v"]["size"]["rule"]["fal_values"] == [5.0, 10.0]
    assert SIZED["kling-o3-t2v"]["size"]["rule"]["fal_values"][0] == 3.0
    assert SIZED["seedance-25-t2v"]["size"]["rule"]["fal_values"][0] == 4.0
    assert SIZED["flux-3-t2v"]["size"]["rule"]["fal_values"][0] == 5.0
    for cap, low in br.FRAMES_MIN.items():
        assert SIZED[cap]["size"]["rule"]["fal_min"] == low, cap
        assert SDK[cap]["size"]["rule"]["fal_min"] == low, cap


@pytest.mark.parametrize("cap", sorted(c for c, e in SIZED.items() if e["size"]["rule"].get("fal_values")))
def test_a_duration_enum_is_exactly_what_is_priced(cap):
    """Every length fal lists (up to our max) is priced; every other whole second up to the max is refused."""
    size = SIZED[cap]["size"]
    rule = size["rule"]
    values = rule["fal_values"]
    enum = [sv._number(v) for v in FAL[cap]["fields"][rule["param"]]["enum"] if sv._number(v) is not None]
    # every listed length up to the max; a length fal lists but does not serve for this endpoint is cut by CHOSEN_MAX
    # (Ray 3.2 image-to-video: "10s is not available for image-to-video")
    assert values == sorted(n for n in set(enum) if n <= size["max"] + sv.EPSILON), cap
    assert values == sorted(set(enum)) or cap in br.CHOSEN_MAX, cap
    for n in range(1, int(size["max"]) + 1):
        cost, _, reason = sv.request_cost(size, {rule["param"]: n}, limits=False)
        if any(abs(n - v) <= sv.EPSILON for v in values):
            assert reason is None and cost > 0, (cap, n, reason)
        else:
            assert reason == (sv.BELOW_MIN if n < values[0] else sv.NOT_ACCEPTED), (cap, n, reason)
    # Above fal's longest length (= our max): still our max's refusal, as before (R3: seedance 32 s is above_max).
    assert sv.request_cost(size, {rule["param"]: values[-1] + 1})[2] == sv.ABOVE_MAX
    assert sv.request_cost(size, {rule["param"]: values[-1] + 1}, limits=False)[2] is None


@pytest.mark.parametrize("cap", sorted(br.FRAMES_MIN))
def test_frames_below_fals_minimum_are_refused_and_from_it_priced(cap):
    size = SIZED[cap]["size"]
    low = br.FRAMES_MIN[cap]
    for n in range(1, low):
        assert sv.request_cost(size, {"num_frames": n}, limits=False)[2] == sv.BELOW_MIN, (cap, n)
    for n in (low, low + 1, size["rule"]["default"]):
        cost, _, reason = sv.request_cost(size, {"num_frames": n}, limits=False)
        assert reason is None and cost > 0, (cap, n, reason)


@pytest.mark.parametrize("cap", sorted(br.FRAMES_MIN))
def test_the_published_schema_states_the_frame_minimum(cap):
    """sdk-service serves schemas.json on /capabilities; the Agent refuses a num_frames below `minimum` at plan time
    (invalid_step_input), so the 21 frame items it planned on run 3 are refused there too."""
    prop = SCHEMAS[cap]["input_schema"]["properties"]["num_frames"]
    assert prop["minimum"] == br.FRAMES_MIN[cap] and prop["type"] == "number"


def test_auto_and_an_absent_length_are_left_to_the_size_rule():
    """fal-app on an LCC base app prices fal's own default "auto"; a request without a length gets the default."""
    size = SIZED["seedance-25-t2v"]["size"]
    assert sv.fal_refusal(size["rule"], {"duration": "auto"}) is None
    assert sv.request_cost(size, {}, limits=False)[2] is None
    size = SIZED["ray-32-reframe"]["size"]  # no default duration: the video's measured length sizes it
    assert sv.request_cost(size, {"video_url": "u"}, measured={"video_url": 7.0}, limits=False)[2] is None


@pytest.mark.parametrize("cap", sorted(br.FRAMES_MIN))
def test_every_frame_count_fal_accepts_up_to_our_max_is_priced(cap):
    """Sent as num_frames (not a quantity override): from fal's minimum to our max, every count has a price."""
    size = SIZED[cap]["size"]
    fps = size["rule"]["fps"]
    for n in range(br.FRAMES_MIN[cap], int(size["max"] * fps + sv.EPSILON) + 1):
        cost, _, reason = sv.request_cost(size, {"num_frames": n})
        assert reason is None and cost > 0, (cap, n, reason)
