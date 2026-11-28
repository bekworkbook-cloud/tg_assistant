"""Home Assistant REST / WebSocket client with dynamic discovery of areas and entities."""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator

import aiohttp

log = logging.getLogger(__name__)

CONTROLLABLE_DOMAINS = ("light", "switch", "climate", "fan", "cover", "media_player")
PRESENCE_CLASSES = ("motion", "occupancy", "presence")

DOMAIN_RU = {
    "light": "свет",
    "switch": "розетка/выключатель",
    "climate": "кондиционер/климат",
    "fan": "вентилятор",
    "cover": "шторы/жалюзи",
    "media_player": "медиаплеер",
}

# Jinja template executed by HA: returns every area with its entities as JSON.
AREAS_TEMPLATE = """
{%- set ns = namespace(areas=[]) -%}
{%- for a in areas() -%}
{%- set es = namespace(items=[]) -%}
{%- for s in expand(area_entities(a)) -%}
{%- set es.items = es.items + [{
  "entity_id": s.entity_id,
  "domain": s.domain,
  "name": s.name,
  "state": s.state,
  "last_changed": s.last_changed.isoformat(),
  "device_class": s.attributes.get("device_class"),
  "unit": s.attributes.get("unit_of_measurement"),
  "temperature": s.attributes.get("temperature"),
  "current_temperature": s.attributes.get("current_temperature"),
  "brightness": s.attributes.get("brightness"),
  "hvac_modes": s.attributes.get("hvac_modes")
}] -%}
{%- endfor -%}
{%- set ns.areas = ns.areas + [{"id": a, "name": area_name(a), "entities": es.items}] -%}
{%- endfor -%}
{{ ns.areas | tojson }}
"""

# Russian colloquial aliases → canonical words that may appear in area names
AREA_ALIASES = [
    {"гостиная", "зал", "living", "living room", "салон"},
    {"холл", "коридор", "прихожая", "hall", "hallway"},
    {"кухня", "kitchen", "кухне"},
    {"спальня", "bedroom", "спальне"},
    {"детская", "kids", "детской"},
    {"ванная", "санузел", "туалет", "bathroom", "ванной"},
    {"кабинет", "office", "кабинете"},
]


class HAError(Exception):
    """Home Assistant is unreachable or rejected the request."""


@dataclass
class Entity:
    entity_id: str
    domain: str
    name: str
    state: str
    last_changed: datetime
    device_class: str | None = None
    unit: str | None = None
    temperature: float | None = None
    current_temperature: float | None = None
    brightness: int | None = None
    hvac_modes: list[str] | None = None

    @property
    def is_active(self) -> bool:
        if self.domain in ("light", "switch", "fan"):
            return self.state == "on"
        if self.domain == "climate":
            return self.state not in ("off", "unavailable", "unknown")
        if self.domain == "media_player":
            return self.state in ("playing", "on", "paused")
        if self.domain == "cover":
            return self.state in ("open", "opening")
        return False

    @property
    def is_presence_sensor(self) -> bool:
        return self.domain == "binary_sensor" and self.device_class in PRESENCE_CLASSES


@dataclass
class Area:
    id: str
    name: str
    entities: list[Entity] = field(default_factory=list)

    def by_domain(self, domain: str) -> list[Entity]:
        return [e for e in self.entities if e.domain == domain]

    def active_devices(self) -> list[Entity]:
        return [e for e in self.entities if e.domain in CONTROLLABLE_DOMAINS and e.is_active]

    def presence_sensors(self) -> list[Entity]:
        return [e for e in self.entities if e.is_presence_sensor]

    def recent_motion(self, minutes: int = 20, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        window = now - timedelta(minutes=minutes)
        for s in self.presence_sensors():
            if s.state == "on" or s.last_changed >= window:
                return True
        return False

    def occupied(self) -> bool | None:
        sensors = self.presence_sensors()
        if not sensors:
            return None
        return any(s.state == "on" for s in sensors)


def parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_areas(raw: list[dict]) -> list[Area]:
    areas = []
    for a in raw:
        ents = []
        for e in a.get("entities", []):
            ents.append(
                Entity(
                    entity_id=e["entity_id"],
                    domain=e.get("domain") or e["entity_id"].split(".", 1)[0],
                    name=e.get("name") or e["entity_id"],
                    state=str(e.get("state")),
                    last_changed=parse_dt(e["last_changed"]),
                    device_class=e.get("device_class"),
                    unit=e.get("unit"),
                    temperature=e.get("temperature"),
                    current_temperature=e.get("current_temperature"),
                    brightness=e.get("brightness"),
                    hvac_modes=e.get("hvac_modes"),
                )
            )
        areas.append(Area(id=a["id"], name=a.get("name") or a["id"], entities=ents))
    return areas


def _norm(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").replace("-", " ").replace("_", " ").split())


def resolve_area(query: str, areas: list[Area]) -> tuple[Area | None, list[str]]:
    """Find the area the user meant. Returns (area, candidates); area is None when ambiguous/unknown."""
    q = _norm(query)
    for prep in ("во ", "в ", "на ", "in the ", "in "):
        if q.startswith(prep):
            q = q[len(prep):]
            break
    if not q:
        return None, [a.name for a in areas]
    names = {a.id: _norm(a.name) for a in areas}

    def pick(matches: list[Area]) -> tuple[Area | None, list[str]] | None:
        if len(matches) == 1:
            return matches[0], []
        if len(matches) > 1:
            return None, [a.name for a in matches]
        return None

    exact = [a for a in areas if names[a.id] == q or _norm(a.id) == q]
    if r := pick(exact):
        return r

    # crude Russian stemming: "спальне"/"спальня" → "спальн", "зале" → "зал"
    def stem(t: str) -> str:
        while len(t) > 3 and t[-1] in "аеиоуыэюяйь":
            t = t[:-1]
        return t

    terms = {q}
    for group in AREA_ALIASES:
        if stem(q) in {stem(g) for g in group}:
            terms |= group
    stems = {stem(t) for t in terms}
    sub = [a for a in areas if any(s in names[a.id] for s in stems)]
    if r := pick(sub):
        return r

    close = difflib.get_close_matches(q, list(names.values()), n=3, cutoff=0.6)
    matched = [a for a in areas if names[a.id] in close]
    if r := pick(matched):
        return r
    return None, [a.name for a in areas]


class HAClient:
    def __init__(self, rest_url: str, ws_url: str, token: str, *, cache_ttl: float = 60.0) -> None:
        self.rest_url = rest_url.rstrip("/")
        self.ws_url = ws_url
        self.token = token
        self.cache_ttl = cache_ttl
        self._session: aiohttp.ClientSession | None = None
        self._areas: list[Area] | None = None
        self._areas_at = 0.0
        self._areas_lock = asyncio.Lock()

    @classmethod
    def from_env(cls) -> "HAClient":
        if token := os.environ.get("SUPERVISOR_TOKEN"):
            return cls("http://supervisor/core/api", "ws://supervisor/core/websocket", token)
        base = os.environ.get("HA_URL", "http://homeassistant.local:8123").rstrip("/")
        ws = base.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"
        return cls(base + "/api", ws, os.environ.get("HA_TOKEN", ""))

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        s = await self.session()
        url = f"{self.rest_url}{path}"
        try:
            async with s.request(method, url, headers=self.headers, **kwargs) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise HAError(f"HA {method} {path} → HTTP {resp.status}: {text[:200]}")
                if resp.content_type == "application/json":
                    return json.loads(text) if text else None
                return text
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise HAError(f"Home Assistant недоступен: {exc.__class__.__name__}") from exc

    async def ping(self) -> bool:
        data = await self._request("GET", "/")
        return isinstance(data, dict) and "message" in data

    async def render_template(self, template: str) -> str:
        return await self._request("POST", "/template", json={"template": template})

    async def get_areas(self, force: bool = False) -> list[Area]:
        async with self._areas_lock:
            if not force and self._areas is not None and time.monotonic() - self._areas_at < self.cache_ttl:
                return self._areas
            raw = await self.render_template(AREAS_TEMPLATE)
            try:
                self._areas = parse_areas(json.loads(raw))
            except (ValueError, KeyError) as exc:
                raise HAError(f"Не удалось разобрать список зон: {exc}") from exc
            self._areas_at = time.monotonic()
            log.debug("Discovered %d areas", len(self._areas))
            return self._areas

    def invalidate(self) -> None:
        self._areas_at = 0.0

    async def get_states(self) -> list[dict]:
        return await self._request("GET", "/states")

    async def get_state(self, entity_id: str) -> dict | None:
        try:
            return await self._request("GET", f"/states/{entity_id}")
        except HAError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise

    async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> list[dict]:
        log.info("HA service %s.%s %s", domain, service, data)
        result = await self._request("POST", f"/services/{domain}/{service}", json=data)
        self.invalidate()
        return result if isinstance(result, list) else []

    async def get_history(
        self, entity_ids: list[str], start: datetime, end: datetime | None = None
    ) -> dict[str, list[dict]]:
        if not entity_ids:
            return {}
        params = {
            "filter_entity_id": ",".join(entity_ids),
            "minimal_response": "",
            "no_attributes": "",
        }
        if end:
            params["end_time"] = end.isoformat()
        data = await self._request("GET", f"/history/period/{start.isoformat()}", params=params)
        out: dict[str, list[dict]] = {}
        for series in data or []:
            if series:
                eid = series[0].get("entity_id")
                for point in series:
                    point.setdefault("entity_id", eid)
                out[eid] = series
        return out

    async def state_changes(self) -> AsyncIterator[dict]:
        """Yield `state_changed` event data from the HA WebSocket API. Raises HAError on disconnect."""
        s = await self.session()
        try:
            async with s.ws_connect(self.ws_url, heartbeat=30, timeout=aiohttp.ClientWSTimeout(ws_close=10)) as ws:
                msg = await ws.receive_json()
                if msg.get("type") != "auth_required":
                    raise HAError(f"Unexpected WS greeting: {msg}")
                await ws.send_json({"type": "auth", "access_token": self.token})
                msg = await ws.receive_json()
                if msg.get("type") != "auth_ok":
                    raise HAError("WebSocket auth failed")
                await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": "state_changed"})
                log.info("Subscribed to HA state_changed events")
                async for raw in ws:
                    if raw.type != aiohttp.WSMsgType.TEXT:
                        break
                    msg = json.loads(raw.data)
                    if msg.get("type") == "event":
                        yield msg["event"]["data"]
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise HAError(f"WebSocket error: {exc.__class__.__name__}") from exc
        raise HAError("WebSocket closed")
