from types import SimpleNamespace

import httpx
import pytest

from app.config_manager import MASK
from app.savings_tracker import SavingsService, SavingsStore
from app.web import Services, create_app


@pytest.fixture
async def services(fake_ha, config, tmp_path):
    store = SavingsStore(tmp_path / "s.db")
    await store.open()
    svc = Services(
        config=config,
        ha=fake_ha.client,
        savings=SavingsService(fake_ha.client, config, store),
        tracker=SimpleNamespace(connected=True),
        agent=SimpleNamespace(client=None),
        runner=SimpleNamespace(status="no_token"),
    )
    yield svc
    await store.close()


def client_for(app, ip="172.30.32.2"):
    transport = httpx.ASGITransport(app=app, client=(ip, 1234))
    return httpx.AsyncClient(transport=transport, base_url="http://addon")


async def test_only_ingress_ip_allowed(services):
    app = create_app(services, restrict_ingress=True)
    async with client_for(app, "192.168.1.50") as c:
        assert (await c.get("/api/settings")).status_code == 403
    async with client_for(app) as c:
        r = await c.get("/")
        assert r.status_code == 200 and "AI Telegram Assistant" in r.text
        # UI must only use relative API paths (Ingress prefix)
        assert 'fetch("/' not in r.text and "fetch('/" not in r.text


async def test_settings_roundtrip(services):
    app = create_app(services, restrict_ingress=True)
    async with client_for(app) as c:
        r = await c.post("/api/settings", json={"telegram_token": "1:abc", "tariff": 950, "currency": "$",
                                                 "whitelist": [{"id": 5, "name": "A", "role": "admin"}]})
        body = r.json()
        assert r.status_code == 200 and body["settings"]["telegram_token"] == MASK
        assert set(body["changed"]) == {"telegram_token", "tariff", "currency", "whitelist"}
        r = await c.post("/api/settings", json={"telegram_token": MASK})
        assert r.json()["changed"] == []
        assert services.config.settings.telegram_token == "1:abc"
        bad = await c.post("/api/settings", json={"currency": "EUR"})
        assert bad.status_code == 422


async def test_status_areas_logs_and_savings(services):
    app = create_app(services, restrict_ingress=True)
    async with client_for(app) as c:
        st = (await c.get("/api/status")).json()
        assert st["home_assistant"]["ok"] and st["bot"] == "no_token"
        areas = (await c.get("/api/areas?force=true")).json()
        assert areas["ok"] and areas["areas"][0]["name"] == "Гостиная"
        assert "records" in (await c.get("/api/logs?since=0")).json()
        rep = (await c.get("/api/savings?period=week")).json()
        assert rep["period"] == "week" and rep["total_kwh"] == 0
        png = await c.get("/api/savings.png?period=month")
        assert png.headers["content-type"] == "image/png" and png.content[:4] == b"\x89PNG"
        assert (await c.get("/api/savings?period=decade")).status_code == 400


async def test_telegram_check_without_token(services):
    app = create_app(services, restrict_ingress=True)
    async with client_for(app) as c:
        r = (await c.post("/api/test/telegram")).json()
        assert r == {"ok": False, "error": "Токен не задан"}
