"""Entry point: one asyncio loop running the Ingress web server, the Telegram bot and the savings tracker."""

from __future__ import annotations

import asyncio
import logging
import os

import uvicorn

from .bot import BotRunner
from .config_manager import DATA_DIR, ConfigManager, Settings
from .gemini_agent import GeminiAgent
from .ha_client import HAClient
from .log_buffer import setup_logging
from .savings_tracker import SavingsService, SavingsStore, SavingsTracker
from .tools import ToolContext
from .web import Services, create_app

log = logging.getLogger("app")

BOT_KEYS = {"telegram_token", "proxy_url"}
GEMINI_KEYS = {"gemini_api_key", "model", "fallback_model", "proxy_url", "timezone"}


async def main() -> None:
    setup_logging(logging.DEBUG if os.environ.get("DEBUG") == "1" else logging.INFO)
    config = ConfigManager()
    ha = HAClient.from_env()
    store = SavingsStore(DATA_DIR / "savings.db")
    await store.open()
    savings = SavingsService(ha, config, store)
    tracker = SavingsTracker(ha, config, store)

    def ctx_factory() -> ToolContext:
        return ToolContext(ha=ha, savings=savings, motion_window_min=config.settings.motion_window_min)

    agent = GeminiAgent(ctx_factory)
    agent.configure(config.settings)
    runner = BotRunner(config, agent, ctx_factory)

    async def on_change(settings: Settings, changed: set[str]) -> None:
        if changed & GEMINI_KEYS:
            agent.configure(settings)
        if changed & BOT_KEYS:
            log.info("Hot-reloading Telegram bot")
            await runner.start()

    config.on_change(on_change)

    app = create_app(Services(config=config, ha=ha, savings=savings, tracker=tracker, agent=agent, runner=runner))
    port = int(os.environ.get("INGRESS_PORT", "8099"))
    server = uvicorn.Server(
        uvicorn.Config(app, host="0.0.0.0", port=port, log_level="warning", access_log=False, log_config=None)
    )

    tracker.start()
    await runner.start()
    log.info("Web UI listening on :%d (Ingress)", port)
    try:
        await server.serve()
    finally:
        log.info("Shutting down")
        await runner.stop()
        await tracker.stop()
        await store.close()
        await ha.close()


if __name__ == "__main__":
    asyncio.run(main())
