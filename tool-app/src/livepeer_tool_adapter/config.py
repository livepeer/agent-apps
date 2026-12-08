"""Adapter config — loads orch URL, secret, and tool capability table.

Tool capabilities differ from AI capabilities only in the route target:
each entry maps a capability name to a tool-container endpoint
(``http://ffmpeg:8000/run/ffmpeg-concat`` etc.). The orch / signer flow
is identical.
"""

from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Default Livepeer pricing scale and currency (the values signer-side ticket math uses).
#
# L3 (audit fix 2026-05-21): historically this was 1_000_000 (the old
# wei-per-pixel divisor). Production deployments override to 1 in
# CAPABILITIES_JSON now.
# The default stays 1_000_000 for backwards compatibility with any cap
# rows still set against the old scaling, but operators should always
# set `price_scaling: 1` explicitly on new capabilities. The field is
# load-bearing but functionally a constant in production.
DEFAULT_PRICE_SCALING = 1_000_000


def _price_usd(raw: dict[str, Any]) -> float:
    """`price_usd` of a capability row: a finite number, 0 or above."""
    value = raw.get("price_usd", 0.0)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Capability '{raw.get('name')}' price_usd must be a number, got {value!r}")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"Capability '{raw.get('name')}' price_usd must be 0 or above, got {value!r}")
    return float(value)


@dataclass
class ToolCapability:
    """One row in CAPABILITIES_JSON for the tool adapter.

    Wire-protocol fields (sent to orch via registrar):
        name, container, endpoint, capacity, price_per_unit, price_scaling.

    Display-only fields (returned by /capabilities, never sent to orch):
        unit_kind, pixels_per_unit, display_price_usd, display_unit,
        upstream_provider, upstream_cost_usd, margin_pct, tier, kind.

    The display fields exist so storyboard / CLI / MCP can show humans
    "$0.026 per megapixel" instead of "8.3T wei per pixel × 1M pixels".
    See ``docs/pricing-v1/unit-mapping-recommendation.md`` in storyboard-a3
    for the full rationale.
    """

    name: str
    container: str  # service name in compose (e.g. "ffmpeg")
    endpoint: str  # path on that container (e.g. "/run/ffmpeg-concat")
    capacity: int = 4
    price_per_unit: int = 1
    price_scaling: int = DEFAULT_PRICE_SCALING
    # The fixed USD price of one call, registered with the Livepeer Node (LPA-279). Set from the
    # Agent catalogue by agent-fleet/capabilities/sync_tool_prices.py; 0 only for a free host.
    price_usd: float = 0.0
    description: str = ""
    # Display-only pricing metadata (backwards-compat defaults).
    kind: str = "tool"  # "ai" | "tool" | "mcp"
    tier: str | None = None  # e.g. "image_fast", "video_premium", "tool_docker"
    unit_kind: str = "call"
    pixels_per_unit: int = 1_000_000
    display_unit: str = "call"
    display_price_usd: float = 0.0
    upstream_provider: str | None = None
    upstream_cost_usd: float | None = None
    margin_pct: float | None = None
    # MCP-bridge fields (kind == "mcp"). For tool/ai kinds these stay None.
    mcp_server: str | None = None  # upstream MCP base URL
    mcp_tool: str | None = None  # tool name on the upstream MCP server
    auth_strategy: str | None = None  # e.g. "api_key_header", "bearer"
    auth_header: str | None = None  # e.g. "X-API-Key", "Authorization"
    # Async-polling support (2026-05-22) — for MCP capabilities whose
    # primary tool returns a job_id and a separate tool reports terminal
    # status / fetches the output. Generic: works for ComfyUI Cloud
    # (submit_workflow → get_job_status → get_output), future async
    # Slack bridges, video-rendering MCP services, etc.
    #   - mcp_poll_tool: name of the upstream tool that takes the job_id
    #     and returns `{status, ...}`. Polled until `status` is terminal.
    #   - mcp_fetch_tool: name of an optional fetch tool called once the
    #     job is terminal to retrieve the final output. Omit to use the
    #     last poll response directly.
    #   - mcp_poll_interval_s / mcp_poll_timeout_s: polling cadence and
    #     ceiling. Sensible defaults below.
    # When mcp_poll_tool is unset the bridge runs synchronously
    # (existing behaviour, unchanged for Slack/Drive/Linear/etc).
    mcp_poll_tool: str | None = None
    mcp_fetch_tool: str | None = None
    mcp_poll_interval_s: int = 5
    mcp_poll_timeout_s: int = 600
    # CDN-capability metadata (additive 2026-05-21). Agents use these
    # to pick a CDN by geo / latency when multiple providers are
    # registered (see docs/cdn-as-capability-design-2026-05-21.md).
    # Existing capabilities omit these; the system treats them as
    # optional everywhere. No behavior change for non-CDN rows.
    regions: list[str] = field(default_factory=lambda: ["global"])
    latency_sla_ms: dict[str, int] | None = None  # {"p50": 800, "p95": 2500}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ToolCapability":
        # Tolerate extra keys (operator-specific metadata, future fields).
        kind = str(raw.get("kind", "tool"))
        mcp_server = raw.get("mcp_server")

        # M3 (audit fix 2026-05-21): MCP-bridged capabilities relay the
        # caller's bearer / API-key to the upstream MCP server. If the
        # upstream URL is plaintext HTTP, the auth token goes over the
        # wire in the clear. Reject at registration time — too late to
        # discover this in production.
        if kind == "mcp" and mcp_server:
            if not str(mcp_server).startswith("https://"):
                raise ValueError(
                    f"Capability '{raw.get('name')}' kind=mcp has non-HTTPS "
                    f"mcp_server='{mcp_server}'. Auth tokens cannot be "
                    f"relayed over plaintext HTTP — use an https:// URL."
                )

        # M2 (audit fix 2026-05-21): if both upstream_cost_usd and
        # margin_pct are set, the derived USD ought to match
        # display_price_usd. Warn (don't fail) on >5% drift so an
        # operator who silently bumped display_price_usd without
        # updating upstream tracking gets a logged signal.
        upstream_cost_usd = (
            float(raw["upstream_cost_usd"])
            if raw.get("upstream_cost_usd") is not None else None
        )
        margin_pct = (
            float(raw["margin_pct"])
            if raw.get("margin_pct") is not None else None
        )
        display_price_usd = float(raw.get("display_price_usd", 0.0))
        if (
            upstream_cost_usd is not None
            and margin_pct is not None
            and display_price_usd > 0
        ):
            derived = upstream_cost_usd * (1.0 + margin_pct / 100.0)
            if derived > 0:
                drift_pct = abs(display_price_usd - derived) / derived * 100.0
                if drift_pct > 5.0:
                    logger.warning(
                        "Capability '%s' pricing drift: display_price_usd=%.6f "
                        "but upstream_cost_usd × (1 + margin_pct/100) = %.6f "
                        "(drift %.1f%%). Review or update upstream_cost_usd/margin_pct.",
                        raw.get("name"),
                        display_price_usd,
                        derived,
                        drift_pct,
                    )

        return cls(
            name=str(raw["name"]),
            container=str(raw["container"]),
            endpoint=str(raw["endpoint"]),
            capacity=int(raw.get("capacity", 4)),
            price_per_unit=int(raw.get("price_per_unit", 1)),
            price_scaling=int(raw.get("price_scaling", DEFAULT_PRICE_SCALING)),
            price_usd=_price_usd(raw),
            description=str(raw.get("description", "")),
            kind=kind,
            tier=raw.get("tier"),
            unit_kind=str(raw.get("unit_kind", "call")),
            pixels_per_unit=int(raw.get("pixels_per_unit", 1_000_000)),
            display_unit=str(raw.get("display_unit", raw.get("unit_kind", "call"))),
            display_price_usd=display_price_usd,
            upstream_provider=raw.get("upstream_provider"),
            upstream_cost_usd=upstream_cost_usd,
            margin_pct=margin_pct,
            mcp_server=mcp_server,
            mcp_tool=raw.get("mcp_tool"),
            auth_strategy=raw.get("auth_strategy"),
            auth_header=raw.get("auth_header"),
            regions=list(raw["regions"]) if isinstance(raw.get("regions"), list) else ["global"],
            latency_sla_ms=(
                {k: int(v) for k, v in raw["latency_sla_ms"].items()}
                if isinstance(raw.get("latency_sla_ms"), dict)
                else None
            ),
            mcp_poll_tool=raw.get("mcp_poll_tool"),
            mcp_fetch_tool=raw.get("mcp_fetch_tool"),
            mcp_poll_interval_s=int(raw.get("mcp_poll_interval_s", 5)),
            mcp_poll_timeout_s=int(raw.get("mcp_poll_timeout_s", 600)),
        )

    def to_display_dict(self) -> dict[str, Any]:
        """Public /capabilities row — includes display-only fields."""
        out: dict[str, Any] = {
            "name": self.name,
            "kind": self.kind,
            "container": self.container,
            "endpoint": self.endpoint,
            "capacity": self.capacity,
            "price_per_unit": self.price_per_unit,
            "price_scaling": self.price_scaling,
            "unit_kind": self.unit_kind,
            "pixels_per_unit": self.pixels_per_unit,
            "display_unit": self.display_unit,
            "display_price_usd": self.display_price_usd,
            "description": self.description,
        }
        if self.price_usd > 0:
            # Paid host (LPA-337): list the network price this tool is paid per call, the same
            # `price_info` shape the SDK lists for AI capabilities. `display_price_usd` is left as
            # configured: the Agent prices jobs from it, so the network price must not land there.
            # An unpaid host (price_usd 0) emits nothing here.
            out["price_info"] = {"price_usd": self.price_usd, "currency": "USD", "unit": "fixed"}
        if self.tier is not None:
            out["tier"] = self.tier
        if self.upstream_provider is not None:
            out["upstream_provider"] = self.upstream_provider
        if self.upstream_cost_usd is not None:
            out["upstream_cost_usd"] = self.upstream_cost_usd
        if self.margin_pct is not None:
            out["margin_pct"] = self.margin_pct
        if self.mcp_server is not None:
            out["mcp_server"] = self.mcp_server
        if self.mcp_tool is not None:
            out["mcp_tool"] = self.mcp_tool
        if self.auth_strategy is not None:
            out["auth_strategy"] = self.auth_strategy
        if self.auth_header is not None:
            out["auth_header"] = self.auth_header
        # CDN-capability metadata: emit only when non-default so legacy
        # cap rows stay byte-identical in the /capabilities response.
        if self.regions != ["global"]:
            out["regions"] = list(self.regions)
        if self.latency_sla_ms is not None:
            out["latency_sla_ms"] = dict(self.latency_sla_ms)
        return out

    @property
    def container_url(self) -> str:
        """Default port 8000 — every tool-* container exposes its
        FastAPI on that port. Operators can override via env if needed.
        """
        port = int(os.environ.get(f"TOOL_{self.container.upper().replace('-', '_')}_PORT", "8000"))
        return f"http://{self.container}:{port}{self.endpoint}"


@dataclass
class AdapterConfig:
    """Resolved adapter config from environment."""

    orch_url: str
    orch_secret: str
    adapter_url: str
    adapter_host: str
    adapter_port: int
    backend_timeout: int
    capabilities: list[ToolCapability]
    shared_volume: str
    admin_bearer: str | None = None  # /admin/* endpoint auth
    # The SDK lease of a persistent session: renewed by every SDK heartbeat
    # (LR_FAL_HEARTBEAT_S, 10 s); the session is stopped when it lapses.
    lr_lease_s: float = 60.0
    http_backend_timeout: int | None = None

    @classmethod
    def from_env(cls) -> "AdapterConfig":
        try:
            orch_url = os.environ["ORCH_URL"]
            orch_secret = os.environ["ORCH_SECRET"]
            adapter_url = os.environ["ADAPTER_URL"]
        except KeyError as e:
            raise RuntimeError(f"required env var missing: {e}") from e

        caps_raw = os.environ.get("CAPABILITIES_JSON")
        if not caps_raw:
            raise RuntimeError("CAPABILITIES_JSON env var required (JSON array)")
        try:
            caps_list = json.loads(caps_raw)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"CAPABILITIES_JSON parse error: {e}") from e
        if not isinstance(caps_list, list):
            raise RuntimeError("CAPABILITIES_JSON must be a JSON array")
        capabilities = [ToolCapability.from_dict(c) for c in caps_list]

        raw_lease = (os.environ.get("LR_TOOL_LEASE_S") or "60").strip()
        try:
            lr_lease_s = float(raw_lease)
        except ValueError as e:
            raise RuntimeError(f"LR_TOOL_LEASE_S={raw_lease!r} is not a number of seconds") from e
        if not math.isfinite(lr_lease_s) or lr_lease_s <= 0:
            raise RuntimeError(f"LR_TOOL_LEASE_S={raw_lease!r} must be finite and positive")

        backend_timeout = int(os.environ.get("BACKEND_TIMEOUT", "300"))
        if backend_timeout <= 0:
            raise ValueError("BACKEND_TIMEOUT must be positive")

        return cls(
            orch_url=orch_url,
            orch_secret=orch_secret,
            adapter_url=adapter_url,
            adapter_host=os.environ.get("ADAPTER_HOST", "0.0.0.0"),
            adapter_port=int(os.environ.get("ADAPTER_PORT", "9090")),
            backend_timeout=backend_timeout,
            # Leave time for FFmpeg's 600s passes, input processing and cleanup.
            http_backend_timeout=int(os.environ.get("BACKEND_TIMEOUT", "1210")),
            capabilities=capabilities,
            shared_volume=os.environ.get("SHARED_VOLUME", "/shared"),
            admin_bearer=os.environ.get("ADMIN_BEARER") or None,
            lr_lease_s=lr_lease_s,
        )

    def get_capabilities(self) -> list[ToolCapability]:
        return list(self.capabilities)

    def get_capability(self, name: str) -> ToolCapability | None:
        for c in self.capabilities:
            if c.name == name:
                return c
        return None
