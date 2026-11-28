from datetime import date, datetime, timedelta, timezone

import pytest

from app.dashboard_gen import render_dashboard
from app.savings_tracker import SavingsService, SavingsStore, SavingsTracker, period_bounds

T0 = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)


def ev(entity_id, new, old, at, user_id=None, attrs=None):
    return {
        "entity_id": entity_id,
        "old_state": {"state": old} if old is not None else None,
        "new_state": {
            "state": new,
            "last_changed": at.isoformat(),
            "attributes": attrs or {},
            "context": {"user_id": user_id},
        },
    }


@pytest.fixture
async def tracker(fake_ha, config, tmp_path):
    await config.update({"presence_timeout_min": 2})
    store = SavingsStore(tmp_path / "s.db")
    await store.open()
    tr = SavingsTracker(fake_ha.client, config, store)
    await tr.refresh_topology()
    yield tr
    await store.close()


async def test_auto_off_in_empty_room_is_tracked(tracker):
    # Living room: motion clears at T0, automation turns the light off 5 minutes later
    await tracker.handle_event(ev("binary_sensor.living_motion", "on", "off", T0 - timedelta(minutes=1)))
    await tracker.handle_event(ev("binary_sensor.living_motion", "off", "on", T0))
    await tracker.handle_event(ev("light.living_main", "off", "on", T0 + timedelta(minutes=5)))
    assert await tracker.store.open_entities() == ["light.living_main"]
    # light comes back 2 hours later
    await tracker.handle_event(ev("light.living_main", "on", "off", T0 + timedelta(hours=2, minutes=5)))
    assert await tracker.store.open_entities() == []
    rows = await tracker.store.intervals(T0, T0 + timedelta(days=1))
    assert len(rows) == 1
    assert rows[0]["power_w"] == 15.0
    assert rows[0]["kwh"] == pytest.approx(0.03)  # 15 W × 2 h


async def test_manual_off_and_occupied_room_are_ignored(tracker):
    await tracker.handle_event(ev("binary_sensor.living_motion", "off", "on", T0))
    # user pressed the button in the HA UI
    await tracker.handle_event(ev("light.living_main", "off", "on", T0 + timedelta(minutes=5), user_id="abc"))
    # too soon after presence cleared (timeout 2 min)
    await tracker.handle_event(ev("light.living_floor", "off", "on", T0 + timedelta(minutes=1)))
    assert await tracker.store.open_entities() == []
    # Hall is occupied
    await tracker.handle_event(ev("switch.kettle", "off", "on", T0 + timedelta(minutes=10)))
    assert await tracker.store.open_entities() == []


async def test_presence_return_closes_interval_and_power_sensor_used(tracker):
    # bedroom has been empty for 90 minutes (fixture state), so "now" is a valid auto-off moment
    now = datetime.now(timezone.utc)
    await tracker.handle_event(ev("sensor.bedroom_ac_power", "950", "900", now - timedelta(minutes=30), attrs={"unit_of_measurement": "W"}))
    await tracker.handle_event(ev("climate.bedroom_ac", "off", "cool", now))
    assert await tracker.store.open_entities() == ["climate.bedroom_ac"]
    await tracker.handle_event(ev("binary_sensor.bedroom_presence", "on", "off", now + timedelta(hours=1)))
    rows = await tracker.store.intervals(now, now + timedelta(days=1))
    assert rows[0]["power_w"] == 950 and rows[0]["kwh"] == pytest.approx(0.95)


async def test_override_power(tracker, config):
    await config.update({"entity_power_overrides": {"climate.bedroom_ac": 2000}})
    assert tracker.power_for("climate.bedroom_ac", "climate") == 2000
    assert tracker.power_for("light.x", "light") == 15


async def test_report_from_tracker_splits_days(tracker, config):
    await config.update({"tariff": 1000, "currency": "сум", "timezone": "UTC"})
    start = datetime(2026, 11, 20, 22, 0, tzinfo=timezone.utc)
    await tracker.store.open_interval("climate.bedroom_ac", "Мастер-спальня", "climate", start, 1000)
    await tracker.store.close_interval("climate.bedroom_ac", start + timedelta(hours=4))
    svc = SavingsService(tracker.ha, config, tracker.store)
    rep = await svc.build_report("month", now=datetime(2026, 11, 28, tzinfo=timezone.utc))
    assert rep.source == "addon_tracker"
    assert rep.total_kwh == pytest.approx(4.0)
    assert rep.total_money == pytest.approx(4000)
    assert rep.by_day == {date(2026, 11, 20): pytest.approx(2.0), date(2026, 11, 21): pytest.approx(2.0)}
    assert rep.by_area == {"Мастер-спальня": pytest.approx(4.0)}
    assert rep.events == 1
    png = render_dashboard(rep)
    assert png[:4] == b"\x89PNG"


async def test_report_prefers_ha_sensors(fake_ha, config, tmp_path):
    fake_ha.areas[0]["entities"].append(
        {"entity_id": "sensor.living_energy_saved", "domain": "sensor", "name": "Saved", "state": "5",
         "last_changed": T0.isoformat(), "unit": "kWh"}
    )
    fake_ha.extra_states = []
    fake_ha.history = [[
        {"entity_id": "sensor.living_energy_saved", "state": "1.0", "last_changed": "2026-11-21T10:00:00+00:00"},
        {"state": "2.5", "last_changed": "2026-11-21T20:00:00+00:00"},
        {"state": "unavailable", "last_changed": "2026-11-22T01:00:00+00:00"},
        {"state": "4.0", "last_changed": "2026-11-22T10:00:00+00:00"},
    ]]
    store = SavingsStore(tmp_path / "s.db")
    await store.open()
    svc = SavingsService(fake_ha.client, config, store)
    rep = await svc.build_report("month", now=datetime(2026, 11, 28, tzinfo=timezone.utc))
    assert rep.source == "ha_sensors"
    assert rep.total_kwh == pytest.approx(3.0)
    assert rep.by_area == {"Гостиная": pytest.approx(3.0)}
    await store.close()


def test_period_bounds():
    now = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)
    start, end = period_bounds("today", now, timezone(timedelta(hours=5)))
    assert start == datetime(2026, 11, 27, 19, 0, tzinfo=timezone.utc) and end == now
    assert period_bounds("week", now, timezone.utc)[0] == now - timedelta(days=7)


def test_dashboard_variants():
    from app.savings_tracker import SavingsReport

    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    rep = SavingsReport("year", "за год", now - timedelta(days=365), now, "$", 0.12, "addon_tracker")
    rep.by_area = {f"Комната {i}": float(i) for i in range(1, 12)}
    rep.by_day = {(now - timedelta(days=i)).date(): 0.5 for i in range(0, 365, 3)}
    assert render_dashboard(rep)[:4] == b"\x89PNG"
    empty = SavingsReport("today", "сегодня", now - timedelta(hours=5), now, "руб", 0, "addon_tracker")
    assert render_dashboard(empty)[:4] == b"\x89PNG"
