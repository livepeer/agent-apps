"""livepeer-tool-adapter entry point. Mirrors the AI inference-adapter
main.py shape so operators can read the two side-by-side.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal

from .config import AdapterConfig
from .proxy import ProxyServer
from .lr_registrar import LrRegistrar


def _configure_logging() -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


async def main() -> int:
    _configure_logging()
    log = logging.getLogger("livepeer-tool-adapter")

    config = AdapterConfig.from_env()
    log.info(
        "starting tool-adapter (orch=%s, capabilities=%d)",
        config.orch_url,
        len(config.capabilities),
    )

    proxy = ProxyServer(config)
    sessions = proxy.sessions
    await proxy.start()

    registrar = LrRegistrar(config, sessions=sessions)
    # Retry the initial register loop a few times — orch may not have
    # finished its TLS handshake when the adapter starts.
    for attempt in range(1, 31):
        ok = await registrar.register()
        if ok:
            break
        log.warning(
            "initial registration attempt %d/30 failed, retrying in 5s...",
            attempt,
        )
        await asyncio.sleep(5)
    else:
        log.error("could not register any capability after 30 attempts")
        await sessions.close()
        await registrar.close()
        await proxy.stop()
        return 1

    # Live Runner apps register once at startup (no heartbeat).
    # Park until SIGTERM. Compose sends SIGTERM on `down`; systemd does
    # the same. Graceful shutdown unregisters then closes the server.
    stop_event = asyncio.Event()

    def _on_signal(*_args) -> None:
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _on_signal)
        except NotImplementedError:
            # Windows / restricted env — best-effort.
            pass

    log.info("tool-adapter ready, awaiting shutdown")
    await stop_event.wait()

    log.info("shutting down")
    # Stop live sessions while the registrations (and their session tokens) exist.
    await sessions.close()
    await registrar.close()
    await proxy.stop()
    return 0


def cli() -> None:
    """Console-script entry point so the adapter container can run
    ``livepeer-tool-adapter`` instead of an explicit ``python -m`` path.
    """
    raise SystemExit(asyncio.run(main()))


if __name__ == "__main__":
    cli()
