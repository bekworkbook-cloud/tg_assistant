import pytest

from app.ha_client import HAClient, HAError, parse_areas, resolve_area
from conftest import default_areas


@pytest.fixture
def areas():
    return parse_areas(default_areas())


@pytest.mark.parametrize(
    "query,expected",
    [
        ("Гостиная", "Гостиная"),
        ("гостиная", "Гостиная"),
        ("зал", "Гостиная"),
        ("в зале", "Гостиная"),
        ("в гостиной", "Гостиная"),
        ("гараж", None),
        ("спальня", "Мастер-спальня"),
        ("спальне", "Мастер-спальня"),
        ("мастер спальня", "Мастер-спальня"),
        ("кухне", "Кухня"),
        ("коридор", "Холл"),
        ("kitchen", "Кухня"),
        ("living_room", "Гостиная"),
    ],
)
def test_resolve_area(areas, query, expected):
    found, candidates = resolve_area(query, areas)
    if expected is None:
        assert found is None and candidates
    else:
        assert found is not None and found.name == expected


def test_area_helpers(areas):
    living, bedroom, kitchen, hall = areas
    assert {e.entity_id for e in living.active_devices()} == {"light.living_main", "light.living_floor"}
    assert living.recent_motion(20)  # changed 5 min ago
    assert not bedroom.recent_motion(20)
    assert bedroom.active_devices()[0].entity_id == "climate.bedroom_ac"
    assert bedroom.occupied() is False
    assert kitchen.occupied() is None
    assert hall.occupied() is True


async def test_get_areas_and_service(fake_ha):
    ha = fake_ha.client
    assert await ha.ping()
    areas = await ha.get_areas()
    assert [a.name for a in areas] == ["Гостиная", "Мастер-спальня", "Кухня", "Холл"]
    await ha.call_service("light", "turn_off", {"entity_id": "light.living_main"})
    assert fake_ha.calls == [("light", "turn_off", {"entity_id": "light.living_main"})]
    assert (await ha.get_state("light.living_main"))["state"] == "off"
    assert await ha.get_state("light.nope") is None


async def test_unreachable_ha_raises():
    ha = HAClient("http://127.0.0.1:9/api", "ws://unused", "t")
    with pytest.raises(HAError):
        await ha.get_areas()
    await ha.close()
