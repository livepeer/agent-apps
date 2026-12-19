"""Register tool capabilities with Livepeer Node as fixed-price persistent runners.

The SDK submits to ``POST /<capability>``. Node's app route identifies the
registered capability when a job is admitted.

Only standalone registration imports ``livepeer_gateway``.
"""

from __future__ import annotations

import logging
from contextlib import suppress
from typing import Any

from livepeer_live_runner.sessions import Sessions

from .config import AdapterConfig, ToolCapability

logger = logging.getLogger(__name__)


class LrRegistrar:
    """Registers each tool capability as a Live Runner app and keeps the handles."""

    def __init__(self, config: AdapterConfig, *, sessions: Sessions, register_runner=None) -> None:
        self._config = config
        self._register_runner = register_runner
        self._handles: dict[str, Any] = {}
        sessions.standalone_offering = self.offering

    def offering(self, route_id: str) -> str | None:
        return next((name for name, handle in self._handles.items() if handle.runner_id == route_id), None)

    def _caps(self) -> list[ToolCapability]:
        # MCP-bridged capabilities have no local tool container; they are not
        # part of the tool-app and stay on whatever serves them today.
        return [c for c in self._config.get_capabilities() if c.kind == "tool"]

    @property
    def registered(self) -> list[str]:
        return sorted(self._handles)

    async def register(self) -> bool:
        """Register every capability not yet registered. True when all are."""
        if self._register_runner is None:
            from livepeer_gateway.live_runner import register_runner

            self._register_runner = register_runner
        runner_url = self._config.adapter_url
        for cap in self._caps():
            if cap.name in self._handles:
                continue
            try:
                self._handles[cap.name] = await self._register_runner(
                    self._config.orch_url,
                    secret=self._config.orch_secret,
                    runner_url=runner_url,
                    app=cap.name,
                    mode="persistent",
                    # Livepeer Node accepts a price in USD with unit "hour" or "fixed" (a
                    # price per call). Each tool is paid its catalogue price (LPA-279).
                    # A persistent session is paid once, at reservation, at this price.
                    price=cap.price_usd,
                    currency="USD",
                    unit="fixed",
                    capacity=cap.capacity,
                )
                logger.info("registered LR runner app=%s mode=persistent capacity=%d", cap.name, cap.capacity)
            except Exception as exc:  # noqa: BLE001 — report, caller retries
                logger.warning("LR register failed for %s: %s", cap.name, exc)
        return len(self._handles) == len(self._caps())

    async def close(self) -> None:
        for name, handle in list(self._handles.items()):
            with suppress(Exception):
                await handle.close()
            self._handles.pop(name, None)
