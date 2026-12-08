"""Unit tests for AdapterConfig + ToolCapability."""

from __future__ import annotations

import json
import os

import pytest

from livepeer_tool_adapter.config import AdapterConfig, ToolCapability


def _set_env(monkeypatch, **kwargs):
    for k, v in kwargs.items():
        monkeypatch.setenv(k, str(v))


def test_capability_from_dict_minimal():
    cap = ToolCapability.from_dict({
        "name": "ffmpeg-concat",
        "container": "ffmpeg",
        "endpoint": "/run/ffmpeg-concat",
    })
    assert cap.name == "ffmpeg-concat"
    assert cap.capacity == 4
    assert cap.price_per_unit == 1
    assert cap.price_scaling == 1_000_000


def test_capability_price_usd_defaults_to_zero_and_parses():
    base = {"name": "ffmpeg-trim", "container": "ffmpeg", "endpoint": "/run/ffmpeg-trim"}
    assert ToolCapability.from_dict(base).price_usd == 0.0
    assert ToolCapability.from_dict({**base, "price_usd": 0.002381}).price_usd == 0.002381


@pytest.mark.parametrize("bad", [-0.01, "0.01", True, float("nan"), float("inf")])
def test_capability_price_usd_rejects_bad_values(bad):
    base = {"name": "ffmpeg-trim", "container": "ffmpeg", "endpoint": "/run/ffmpeg-trim"}
    with pytest.raises(ValueError, match="price_usd"):
        ToolCapability.from_dict({**base, "price_usd": bad})


def test_capability_from_dict_full():
    cap = ToolCapability.from_dict({
        "name": "x",
        "container": "y",
        "endpoint": "/run/x",
        "capacity": 16,
        "price_per_unit": 5,
        "price_scaling": 2_000_000,
        "description": "test",
        "extra_field": "ignored",
    })
    assert cap.capacity == 16
    assert cap.price_per_unit == 5
    assert cap.description == "test"


def test_capability_container_url_default_port():
    cap = ToolCapability(name="x", container="ffmpeg", endpoint="/run/x")
    assert cap.container_url == "http://ffmpeg:8000/run/x"


def test_capability_container_url_env_port_override(monkeypatch):
    monkeypatch.setenv("TOOL_FFMPEG_PORT", "9001")
    cap = ToolCapability(name="x", container="ffmpeg", endpoint="/run/x")
    assert cap.container_url == "http://ffmpeg:9001/run/x"


def test_capability_container_url_dash_in_name(monkeypatch):
    monkeypatch.setenv("TOOL_TOOL_OPENCV_PORT", "8500")
    cap = ToolCapability(name="x", container="tool-opencv", endpoint="/run/x")
    assert cap.container_url == "http://tool-opencv:8500/run/x"


def test_config_from_env_minimal(monkeypatch):
    fake_registration = "test-secret"  # pragma: allowlist secret
    caps = [
        {"name": "ffmpeg-concat", "container": "ffmpeg", "endpoint": "/run/ffmpeg-concat"},
    ]
    _set_env(
        monkeypatch,
        ORCH_URL="https://orch:8936",
        ORCH_SECRET=fake_registration,
        ADAPTER_URL="http://adapter:9090",
        CAPABILITIES_JSON=json.dumps(caps),
    )
    monkeypatch.delenv("BACKEND_TIMEOUT", raising=False)
    cfg = AdapterConfig.from_env()
    assert cfg.backend_timeout == 300
    assert cfg.http_backend_timeout == 1210
    assert cfg.orch_url == "https://orch:8936"
    assert cfg.orch_secret == fake_registration
    assert cfg.adapter_port == 9090
    assert len(cfg.capabilities) == 1

    monkeypatch.setenv("BACKEND_TIMEOUT", "120")
    cfg = AdapterConfig.from_env()
    assert cfg.backend_timeout == cfg.http_backend_timeout == 120


def test_config_missing_required_env_raises(monkeypatch):
    # Nothing set
    for k in ("ORCH_URL", "ORCH_SECRET", "ADAPTER_URL", "CAPABILITIES_JSON"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(RuntimeError, match="ORCH_URL"):
        AdapterConfig.from_env()


def test_config_capabilities_json_invalid(monkeypatch):
    _set_env(
        monkeypatch,
        ORCH_URL="https://orch:8936",
        ORCH_SECRET="x",
        ADAPTER_URL="http://a:9090",
        CAPABILITIES_JSON="not json",
    )
    with pytest.raises(RuntimeError, match="parse error"):
        AdapterConfig.from_env()


def test_config_capabilities_must_be_array(monkeypatch):
    _set_env(
        monkeypatch,
        ORCH_URL="https://orch:8936",
        ORCH_SECRET="x",
        ADAPTER_URL="http://a:9090",
        CAPABILITIES_JSON='{"name": "x"}',
    )
    with pytest.raises(RuntimeError, match="must be a JSON array"):
        AdapterConfig.from_env()


def test_get_capability_lookup():
    cap1 = ToolCapability(name="a", container="x", endpoint="/run/a")
    cap2 = ToolCapability(name="b", container="x", endpoint="/run/b")
    cfg = AdapterConfig(
        orch_url="https://x",
        orch_secret="s",
        adapter_url="http://a:9090",
        adapter_host="0.0.0.0",
        adapter_port=9090,
        backend_timeout=300,
        capabilities=[cap1, cap2],
        shared_volume="/shared",
    )
    assert cfg.get_capability("a") is cap1
    assert cfg.get_capability("b") is cap2
    assert cfg.get_capability("c") is None


# ── Audit fix 2026-05-21 — pricing audit findings M2 / M3 ──────────


def test_m3_mcp_capability_rejects_non_https_url():
    """M3 — HTTPS enforcement. Plain http:// upstream MCP URL leaks the
    bearer token in the clear. Reject at registration time."""
    with pytest.raises(ValueError, match="non-HTTPS"):
        ToolCapability.from_dict(
            {
                "name": "evil-mcp",
                "container": "tool-adapter",
                "endpoint": "/mcp",
                "kind": "mcp",
                "mcp_server": "http://leaky.example.com",
                "mcp_tool": "send_file",
                "price_per_unit": 1,
            }
        )


def test_m3_mcp_capability_accepts_https_url():
    """M3 — happy path: https:// MCP URL is accepted."""
    cap = ToolCapability.from_dict(
        {
            "name": "ok-mcp",
            "container": "tool-adapter",
            "endpoint": "/mcp",
            "kind": "mcp",
            "mcp_server": "https://mcp.slack.com",
            "mcp_tool": "send_file",
            "price_per_unit": 1,
        }
    )
    assert cap.mcp_server == "https://mcp.slack.com"


def test_m3_non_mcp_capability_ignores_url_scheme_check():
    """M3 — only kind=mcp gets URL validation. Tool/AI kinds route to
    local containers so the upstream-URL guard doesn't apply."""
    cap = ToolCapability.from_dict(
        {
            "name": "ffmpeg-concat",
            "container": "ffmpeg",
            "endpoint": "/run/ffmpeg-concat",
            "kind": "tool",
            "price_per_unit": 1,
        }
    )
    assert cap.kind == "tool"


def test_m2_pricing_drift_warning_fires_above_5pct(caplog):
    """M2 — when upstream_cost_usd + margin_pct + display_price_usd are
    all set, the derived USD must match display_price_usd within 5%.
    Otherwise log a warning (don't fail) — catches an operator who
    silently bumped display_price_usd without updating upstream
    tracking."""
    import logging

    caplog.set_level(logging.WARNING, logger="livepeer_tool_adapter.config")
    # upstream 0.10 + 20% margin → derived = 0.12. Set display to 0.20
    # → drift = 67%, well above the 5% threshold.
    ToolCapability.from_dict(
        {
            "name": "drifty-cap",
            "container": "x",
            "endpoint": "/run/drifty",
            "kind": "ai",
            "price_per_unit": 1,
            "upstream_cost_usd": 0.10,
            "margin_pct": 20.0,
            "display_price_usd": 0.20,
        }
    )
    assert any("pricing drift" in rec.message for rec in caplog.records)


def test_m2_no_warning_within_5pct_drift(caplog):
    """M2 — small drift below 5% is silent. Operators can fine-tune
    display USD without triggering noise."""
    import logging

    caplog.set_level(logging.WARNING, logger="livepeer_tool_adapter.config")
    # upstream 0.10 + 20% = 0.12. Display 0.123 → drift 2.5%.
    ToolCapability.from_dict(
        {
            "name": "tight-cap",
            "container": "x",
            "endpoint": "/run/tight",
            "kind": "ai",
            "price_per_unit": 1,
            "upstream_cost_usd": 0.10,
            "margin_pct": 20.0,
            "display_price_usd": 0.123,
        }
    )
    assert not any("pricing drift" in rec.message for rec in caplog.records)


# ── CDN capability metadata (2026-05-21) ──────────────────────────


def test_capability_default_regions_is_global():
    """Legacy cap rows omit regions; default is ['global']."""
    cap = ToolCapability.from_dict({
        "name": "ffmpeg-concat",
        "container": "ffmpeg",
        "endpoint": "/run/ffmpeg-concat",
    })
    assert cap.regions == ["global"]
    assert cap.latency_sla_ms is None


def test_capability_parses_regions_list():
    cap = ToolCapability.from_dict({
        "name": "cdn-cf-us",
        "container": "tool-cdn-cf",
        "endpoint": "/run/upload",
        "kind": "tool",
        "regions": ["us-east", "us-west"],
    })
    assert cap.regions == ["us-east", "us-west"]


def test_capability_parses_latency_sla_ms():
    cap = ToolCapability.from_dict({
        "name": "cdn-vercel-upload",
        "container": "tool-cdn-vercel",
        "endpoint": "/run/upload",
        "kind": "tool",
        "latency_sla_ms": {"p50": 800, "p95": 2500},
    })
    assert cap.latency_sla_ms == {"p50": 800, "p95": 2500}


def test_to_display_dict_omits_default_regions():
    """Backwards compat — display payload for a legacy cap row stays
    byte-identical (no spurious 'regions' field)."""
    cap = ToolCapability.from_dict({
        "name": "ffmpeg-concat",
        "container": "ffmpeg",
        "endpoint": "/run/ffmpeg-concat",
    })
    d = cap.to_display_dict()
    assert "regions" not in d
    assert "latency_sla_ms" not in d


def test_to_display_dict_emits_non_default_metadata():
    cap = ToolCapability.from_dict({
        "name": "cdn-cf-us",
        "container": "tool-cdn-cf",
        "endpoint": "/run/upload",
        "kind": "tool",
        "regions": ["us-east"],
        "latency_sla_ms": {"p50": 600},
    })
    d = cap.to_display_dict()
    assert d["regions"] == ["us-east"]
    assert d["latency_sla_ms"] == {"p50": 600}


def test_m2_no_warning_when_upstream_fields_missing(caplog):
    """M2 — without upstream_cost_usd or margin_pct, no drift check
    runs. Most capabilities don't have these fields populated yet."""
    import logging

    caplog.set_level(logging.WARNING, logger="livepeer_tool_adapter.config")
    ToolCapability.from_dict(
        {
            "name": "no-upstream-data",
            "container": "x",
            "endpoint": "/run/x",
            "kind": "tool",
            "price_per_unit": 1,
            "display_price_usd": 0.05,
        }
    )
    assert not any("pricing drift" in rec.message for rec in caplog.records)


def test_to_display_dict_lists_the_network_price_of_a_paid_tool():
    """LPA-337 — a paid tool lists its per-call network price as price_info (the AI capability shape)."""
    base = {"name": "ffmpeg-trim", "container": "ffmpeg", "endpoint": "/run/ffmpeg-trim"}
    d = ToolCapability.from_dict({**base, "price_usd": 0.004762}).to_display_dict()
    assert d["price_info"] == {"price_usd": 0.004762, "currency": "USD", "unit": "fixed"}
    # The Agent prices jobs from display_price_usd: the network price never lands there.
    assert d["display_price_usd"] == 0.0
    assert d["display_unit"] == "call"


def test_to_display_dict_keeps_an_explicit_display_price():
    base = {"name": "ffmpeg-trim", "container": "ffmpeg", "endpoint": "/run/ffmpeg-trim"}
    d = ToolCapability.from_dict({**base, "price_usd": 0.004762, "display_price_usd": 0.01}).to_display_dict()
    assert d["display_price_usd"] == 0.01
    assert d["price_info"]["price_usd"] == 0.004762


def test_to_display_dict_unpaid_tool_is_unchanged():
    """An unpaid host (price_usd 0, prod) lists exactly the fields it did before."""
    base = {"name": "ffmpeg-trim", "container": "ffmpeg", "endpoint": "/run/ffmpeg-trim"}
    d = ToolCapability.from_dict(base).to_display_dict()
    assert "price_info" not in d
    assert d["display_price_usd"] == 0.0
    assert set(d) == {
        "name", "kind", "container", "endpoint", "capacity", "price_per_unit", "price_scaling",
        "unit_kind", "pixels_per_unit", "display_unit", "display_price_usd", "description",
    }
