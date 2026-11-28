"""Shared fixtures: an in-process fake Home Assistant REST API."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

os.environ.setdefault("MPLBACKEND", "Agg")

from app.config_manager import ConfigManager  # noqa: E402
from app.ha_client import HAClient  # noqa: E402

NOW = datetime.now(timezone.utc)


def ent(entity_id, state, minutes_ago=60, **attrs):
    return {
        "entity_id": entity_id,
        "domain": entity_id.split(".")[0],
        "name": attrs.pop("name", entity_id.split(".")[1].replace("_", " ").title()),
        "state": state,
        "last_changed": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
        "device_class": attrs.get("device_class"),
        "unit": attrs.get("unit"),
        "temperature": attrs.get("temperature"),
        "current_temperature": attrs.get("current_temperature"),
        "brightness": attrs.get("brightness"),
        "hvac_modes": attrs.get("hvac_modes"),
    }


def default_areas():
    return [
        {
            "id": "living_room",
            "name": "Гостиная",
            "entities": [
                ent("light.living_main", "on", brightness=255, name="Люстра"),
                ent("light.living_floor", "on", brightness=128, name="Торшер"),
                ent("binary_sensor.living_motion", "off", minutes_ago=5, device_class="motion"),
                ent("sensor.living_temp", "24.5", device_class="temperature"),
            ],
        },
        {
            "id": "master_bedroom",
            "name": "Мастер-спальня",
            "entities": [
                ent("climate.bedroom_ac", "cool", temperature=22, current_temperature=25,
                    hvac_modes=["off", "cool", "heat", "auto"], name="Кондиционер"),
                ent("light.bedroom", "off"),
                ent("binary_sensor.bedroom_presence", "off", minutes_ago=90, device_class="occupancy"),
            ],
        },
        {"id": "kitchen", "name": "Кухня", "entities": [ent("switch.kettle", "off", name="Чайник")]},
        {"id": "hall", "name": "Холл", "entities": [ent("binary_sensor.hall_motion", "on", 1, device_class="motion")]},
    ]


class FakeHA:
    def __init__(self) -> None:
        self.areas = default_areas()
        self.calls: list[tuple[str, str, dict]] = []
        self.fail_services: set[tuple[str, str]] = set()
        self.extra_states: list[dict] = []
        self.history: list[list[dict]] = []
        app = web.Application()
        app.router.add_get("/api/", self.root)
        app.router.add_post("/api/template", self.template)
        app.router.add_post("/api/services/{domain}/{service}", self.service)
        app.router.add_get("/api/states", self.states)
        app.router.add_get("/api/states/{eid}", self.state)
        app.router.add_get("/api/history/period/{start}", self.hist)
        self.app = app

    def find(self, eid):
        for a in self.areas:
            for e in a["entities"]:
                if e["entity_id"] == eid:
                    return e
        return None

    def as_state(self, e):
        attrs = {k: e[k] for k in ("device_class", "temperature", "current_temperature", "brightness") if e.get(k) is not None}
        if e.get("unit"):
            attrs["unit_of_measurement"] = e["unit"]
        return {"entity_id": e["entity_id"], "state": e["state"], "attributes": attrs, "last_changed": e["last_changed"]}

    async def root(self, request):
        return web.json_response({"message": "API running."})

    async def template(self, request):
        return web.Response(text=json.dumps(self.areas, ensure_ascii=False), content_type="text/plain")

    async def service(self, request):
        domain, service = request.match_info["domain"], request.match_info["service"]
        data = await request.json()
        self.calls.append((domain, service, data))
        if (domain, service) in self.fail_services:
            return web.Response(status=400, text="Service not supported")
        e = self.find(data["entity_id"])
        if e:
            if service == "turn_off":
                e["state"] = "off"
            elif service == "turn_on":
                e["state"] = "on" if domain != "climate" else "cool"
                if "brightness_pct" in data:
                    e["brightness"] = round(data["brightness_pct"] * 255 / 100)
            elif service == "set_temperature":
                e["temperature"] = data["temperature"]
            elif service == "set_hvac_mode":
                e["state"] = data["hvac_mode"]
            return web.json_response([self.as_state(e)])
        return web.json_response([])

    async def states(self, request):
        out = [self.as_state(e) for a in self.areas for e in a["entities"]]
        return web.json_response(out + self.extra_states)

    async def state(self, request):
        e = self.find(request.match_info["eid"])
        if not e:
            return web.Response(status=404, text="Entity not found.")
        return web.json_response(self.as_state(e))

    async def hist(self, request):
        return web.json_response(self.history)


@pytest.fixture
async def fake_ha():
    fake = FakeHA()
    server = TestServer(fake.app)
    await server.start_server()
    client = HAClient(str(server.make_url("/api")), "ws://unused", "token", cache_ttl=0)
    fake.client = client
    yield fake
    await client.close()
    await server.close()


@pytest.fixture
def config(tmp_path):
    return ConfigManager(tmp_path / "settings.json")
