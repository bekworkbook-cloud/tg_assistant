import pytest

from app import tools
from app.savings_tracker import SavingsService, SavingsStore
from app.tools import ToolContext, control_devices, execute_tool, get_home_status, get_savings_report


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def _sleep(_):
        return None

    monkeypatch.setattr(tools.asyncio, "sleep", _sleep)


@pytest.fixture
async def ctx(fake_ha, config, tmp_path):
    store = SavingsStore(tmp_path / "s.db")
    await store.open()
    yield ToolContext(ha=fake_ha.client, savings=SavingsService(fake_ha.client, config, store))
    await store.close()


async def test_home_status_whole_house(ctx):
    r = await get_home_status(ctx)
    names = {a["area"] for a in r["areas"]}
    assert names == {"Гостиная", "Мастер-спальня", "Холл"}  # kitchen is quiet
    assert r["quiet_areas"] == ["Кухня"]
    assert r["rooms_with_lights_on"] == 1
    assert r["active_devices_total"] == 3
    living = next(a for a in r["areas"] if a["area"] == "Гостиная")
    assert living["recent_motion"] is True and living["room_temperature"] == 24.5


async def test_home_status_single_room_and_unknown(ctx):
    r = await get_home_status(ctx, "спальня")
    assert r["scope"] == "Мастер-спальня"
    ac = r["areas"][0]["active_devices"][0]
    assert ac["target_temperature"] == 22 and ac["current_temperature"] == 25
    bad = await get_home_status(ctx, "гараж")
    assert "error" in bad and "Кухня" in bad["candidates"]


async def test_turn_off_lights_in_room(ctx, fake_ha):
    r = await control_devices(ctx, "зал", "light", "turn_off")
    assert r["ok"]
    assert {d["state"] for d in r["devices"]} == {"off"}
    assert {c[2]["entity_id"] for c in fake_ha.calls} == {"light.living_main", "light.living_floor"}


async def test_set_temperature_and_validation(ctx, fake_ha):
    r = await control_devices(ctx, "Мастер-спальня", "climate", "set_temperature", "23")
    assert r["ok"] and r["devices"][0]["target_temperature"] == 23.0
    bad = await control_devices(ctx, "Мастер-спальня", "climate", "set_temperature", "60")
    assert not bad["ok"] and "10–35" in bad["error"]
    wrong = await control_devices(ctx, "Гостиная", "light", "set_temperature", "23")
    assert not wrong["ok"]


async def test_brightness_and_device_filter(ctx, fake_ha):
    r = await control_devices(ctx, "Гостиная", "light", "set_brightness", 40, device="торшер")
    assert r["ok"] and len(r["devices"]) == 1 and r["devices"][0]["brightness_pct"] == 40
    assert fake_ha.calls == [("light", "turn_on", {"entity_id": "light.living_floor", "brightness_pct": 40})]
    missing = await control_devices(ctx, "Гостиная", "light", "turn_on", device="бра")
    assert "error" in missing and "Торшер" in missing["available"]


async def test_no_devices_of_domain(ctx):
    r = await control_devices(ctx, "Кухня", "climate", "turn_on")
    assert r["ok"] is False and "нет устройств" in r["error"]


async def test_climate_turn_on_fallback_to_hvac_mode(ctx, fake_ha):
    fake_ha.find("climate.bedroom_ac")["state"] = "off"
    fake_ha.fail_services.add(("climate", "turn_on"))
    r = await control_devices(ctx, "спальня", "climate", "turn_on")
    assert r["ok"] and r["devices"][0]["state"] == "cool"
    assert ("climate", "set_hvac_mode", {"entity_id": "climate.bedroom_ac", "hvac_mode": "cool"}) in fake_ha.calls


async def test_service_error_reported(ctx, fake_ha):
    fake_ha.fail_services.add(("switch", "turn_on"))
    r = await control_devices(ctx, "Кухня", "switch", "turn_on")
    assert r["ok"] is False and r["errors"][0]["device"] == "Чайник"


async def test_whole_house_lights_off(ctx, fake_ha):
    r = await control_devices(ctx, "весь дом", "light", "turn_off")
    assert r["ok"] and len(r["devices"]) == 3


async def test_savings_report_queues_png(ctx):
    r = await get_savings_report(ctx, "week")
    assert r["period"] == "week" and r["total_kwh"] == 0
    png, caption = ctx.pending_photos[0]
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and "кВт·ч" in caption


async def test_execute_tool_handles_bad_args(ctx):
    r = await execute_tool(ctx, "control_devices", {"area": "Кухня"})
    assert "error" in r
    assert "error" in await execute_tool(ctx, "rm_rf", {})


async def test_ha_down_gives_error(config, tmp_path):
    from app.ha_client import HAClient

    ha = HAClient("http://127.0.0.1:9/api", "ws://x", "t")
    store = SavingsStore(tmp_path / "x.db")
    await store.open()
    ctx = ToolContext(ha=ha, savings=SavingsService(ha, config, store))
    r = await get_home_status(ctx)
    assert "недоступен" in r["error"]
    r = await control_devices(ctx, "Кухня", "light", "turn_on")
    assert "error" in r
    await store.close()
    await ha.close()
