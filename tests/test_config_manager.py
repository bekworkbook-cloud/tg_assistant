import json

import pytest
from pydantic import ValidationError

from app.config_manager import MASK, ConfigManager


async def test_defaults_when_missing(config):
    assert config.settings.telegram_token == ""
    assert config.settings.currency == "сум"


async def test_update_persists_and_masks(config):
    await config.update({"telegram_token": "123:abc", "gemini_api_key": "AIzaKEY", "tariff": 900})
    raw = json.loads(config.path.read_text(encoding="utf-8"))
    assert raw["telegram_token"] == "123:abc"
    masked = config.settings.masked()
    assert masked["telegram_token"] == MASK and masked["gemini_api_key"] == MASK
    assert masked["proxy_url"] == ""  # empty secrets are not masked
    # reload from disk
    assert ConfigManager(config.path).settings.tariff == 900


async def test_mask_keeps_secret_and_empty_clears(config):
    await config.update({"telegram_token": "123:abc", "proxy_url": "http://p:1"})
    _, changed = await config.update({"telegram_token": MASK, "proxy_url": ""})
    assert config.settings.telegram_token == "123:abc"
    assert config.settings.proxy_url == ""
    assert changed == {"proxy_url"}


async def test_callbacks_receive_changed_keys(config):
    seen = []

    async def cb(settings, changed):
        seen.append(changed)

    config.on_change(cb)
    await config.update({"model": "gemini-x"})
    await config.update({"model": "gemini-x"})  # no change → no callback
    assert seen == [{"model"}]


async def test_invalid_values_rejected(config):
    with pytest.raises(ValidationError):
        await config.update({"currency": "EUR"})
    assert config.settings.currency == "сум"


async def test_whitelist(config):
    await config.update({"whitelist": [{"id": 42, "name": "Owner", "role": "admin"}]})
    assert config.settings.is_allowed(42)
    assert not config.settings.is_allowed(7)
    assert not config.settings.is_allowed(None)


def test_corrupted_file_falls_back_to_defaults(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text("{not json", encoding="utf-8")
    assert ConfigManager(p).settings.model
