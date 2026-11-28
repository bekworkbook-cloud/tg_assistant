"""Persistent add-on settings stored in /data/settings.json with hot-reload callbacks."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, Field, field_validator

log = logging.getLogger(__name__)

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
SECRET_FIELDS = ("telegram_token", "gemini_api_key", "proxy_url")
MASK = "••••••"

DEFAULT_MODEL = "gemini-3.8-flash"


class WhitelistUser(BaseModel):
    id: int
    name: str = ""
    role: str = "user"


class Settings(BaseModel):
    telegram_token: str = ""
    gemini_api_key: str = ""
    model: str = DEFAULT_MODEL
    fallback_model: str = "gemini-3.5-flash-lite"
    proxy_url: str = ""
    whitelist: list[WhitelistUser] = Field(default_factory=list)
    tariff: float = 0.0
    currency: Literal["сум", "руб", "$"] = "сум"
    # Rated power used when an entity has no Powercalc / power sensor
    default_power_w: dict[str, float] = Field(
        default_factory=lambda: {"light": 15.0, "climate": 1200.0, "switch": 100.0, "fan": 40.0}
    )
    entity_power_overrides: dict[str, float] = Field(default_factory=dict)
    presence_timeout_min: int = Field(default=5, ge=0, le=240)
    motion_window_min: int = Field(default=20, ge=1, le=240)
    timezone: str = ""

    @field_validator("proxy_url", "telegram_token", "gemini_api_key", "model", "fallback_model")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    def is_allowed(self, user_id: int | None) -> bool:
        return user_id is not None and any(u.id == user_id for u in self.whitelist)

    def masked(self) -> dict[str, Any]:
        data = self.model_dump()
        for key in SECRET_FIELDS:
            if data.get(key):
                data[key] = MASK
        return data


ChangeCallback = Callable[[Settings, set[str]], Awaitable[None]]


class ConfigManager:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or DATA_DIR / "settings.json"
        self._lock = asyncio.Lock()
        self._callbacks: list[ChangeCallback] = []
        self.settings = self._load()

    def _load(self) -> Settings:
        if not self.path.exists():
            return Settings()
        try:
            return Settings.model_validate(json.loads(self.path.read_text(encoding="utf-8")))
        except Exception as exc:  # corrupted file must not brick the add-on
            log.error("Failed to read %s (%s); using defaults", self.path, exc)
            return Settings()

    def _write(self, settings: Settings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(settings.model_dump(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def on_change(self, callback: ChangeCallback) -> None:
        self._callbacks.append(callback)

    async def update(self, patch: dict[str, Any]) -> tuple[Settings, set[str]]:
        """Merge `patch` into current settings. Masked/empty secrets keep their old value."""
        async with self._lock:
            current = self.settings.model_dump()
            for key in SECRET_FIELDS:
                if key in patch and patch[key] in (MASK, None):
                    patch.pop(key)
            merged = {**current, **patch}
            new = Settings.model_validate(merged)
            changed = {k for k in current if current[k] != new.model_dump()[k]}
            self._write(new)
            self.settings = new
        if changed:
            log.info("Settings updated: %s", ", ".join(sorted(changed)))
            for cb in self._callbacks:
                try:
                    await cb(new, changed)
                except Exception:
                    log.exception("Settings change callback failed")
        return new, changed
