"""Energy-savings accounting.

Two sources are supported:

1. Home Assistant sensors named by convention ``sensor.*energy_saved*`` (kWh, total_increasing),
   e.g. built with Powercalc / utility_meter. If any exist, reports are built from their history.
2. The add-on's own tracker: it listens to HA ``state_changed`` events and, when a light / AC / switch
   in an area is switched off by an automation while the area's presence sensors report nobody,
   opens an "auto-off" interval. The interval closes when the device is switched back on or presence
   returns. Saved energy = rated power × interval length. Intervals are stored in SQLite.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite

from .ha_client import HAClient, HAError, parse_dt

if TYPE_CHECKING:
    from .config_manager import ConfigManager, Settings

log = logging.getLogger(__name__)

TRACKED_DOMAINS = ("light", "switch", "climate", "fan")
MAX_INTERVAL = timedelta(hours=24)
PERIODS = {"today": "сегодня", "week": "за 7 дней", "month": "за 30 дней", "year": "за год"}
NO_AREA = "Без зоны"

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id TEXT NOT NULL,
    area TEXT NOT NULL,
    domain TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT,
    power_w REAL NOT NULL,
    kwh REAL
);
CREATE INDEX IF NOT EXISTS idx_events_start ON events(start);
CREATE INDEX IF NOT EXISTS idx_events_open ON events(entity_id, end);
"""


def get_tz(settings: "Settings") -> ZoneInfo | timezone:
    name = settings.timezone or os.environ.get("TZ", "")
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            log.warning("Unknown timezone %r, using UTC", name)
    return timezone.utc


def period_bounds(period: str, now: datetime, tz) -> tuple[datetime, datetime]:
    local = now.astimezone(tz)
    if period == "today":
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "week":
        start = local - timedelta(days=7)
    elif period == "year":
        start = local - timedelta(days=365)
    else:
        start = local - timedelta(days=30)
    return start.astimezone(timezone.utc), now


def _kwh(power_w: float, start: datetime, end: datetime) -> float:
    end = min(end, start + MAX_INTERVAL)
    return max(0.0, (end - start).total_seconds()) / 3600 * power_w / 1000


@dataclass
class SavingsReport:
    period: str
    period_label: str
    start: datetime
    end: datetime
    currency: str
    tariff: float
    source: str  # "ha_sensors" | "addon_tracker"
    by_area: dict[str, float] = field(default_factory=dict)
    by_day: dict[date, float] = field(default_factory=dict)
    by_domain: dict[str, float] = field(default_factory=dict)
    events: int = 0
    tz: object = timezone.utc

    @property
    def local_start(self) -> date:
        return self.start.astimezone(self.tz).date()

    @property
    def local_end(self) -> date:
        return self.end.astimezone(self.tz).date()

    @property
    def total_kwh(self) -> float:
        return round(sum(self.by_area.values()), 3)

    @property
    def total_money(self) -> float:
        return round(self.total_kwh * self.tariff, 2)

    def as_dict(self) -> dict:
        return {
            "period": self.period,
            "period_label": self.period_label,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "total_kwh": self.total_kwh,
            "total_money": self.total_money,
            "currency": self.currency,
            "tariff": self.tariff,
            "events": self.events,
            "source": self.source,
            "by_area": {k: round(v, 3) for k, v in sorted(self.by_area.items(), key=lambda kv: -kv[1])},
            "by_day": {d.isoformat(): round(v, 3) for d, v in sorted(self.by_day.items())},
        }


class SavingsStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._db: aiosqlite.Connection | None = None

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(SCHEMA)
        await self._db.commit()

    async def close(self) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("SavingsStore is not opened")
        return self._db

    async def open_interval(self, entity_id: str, area: str, domain: str, start: datetime, power_w: float) -> bool:
        async with self.db.execute(
            "SELECT 1 FROM events WHERE entity_id=? AND end IS NULL", (entity_id,)
        ) as cur:
            if await cur.fetchone():
                return False
        await self.db.execute(
            "INSERT INTO events(entity_id, area, domain, start, power_w) VALUES (?,?,?,?,?)",
            (entity_id, area, domain, start.isoformat(), power_w),
        )
        await self.db.commit()
        return True

    async def close_interval(self, entity_id: str, end: datetime) -> float | None:
        async with self.db.execute(
            "SELECT id, start, power_w FROM events WHERE entity_id=? AND end IS NULL", (entity_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        kwh = _kwh(row["power_w"], parse_dt(row["start"]), end)
        await self.db.execute("UPDATE events SET end=?, kwh=? WHERE id=?", (end.isoformat(), kwh, row["id"]))
        await self.db.commit()
        return kwh

    async def open_entities(self, area: str | None = None) -> list[str]:
        sql, args = "SELECT entity_id FROM events WHERE end IS NULL", ()
        if area is not None:
            sql, args = sql + " AND area=?", (area,)
        async with self.db.execute(sql, args) as cur:
            return [r["entity_id"] for r in await cur.fetchall()]

    async def intervals(self, start: datetime, end: datetime) -> list[dict]:
        """Intervals overlapping [start, end]; open ones are treated as ending at `end`."""
        async with self.db.execute(
            "SELECT * FROM events WHERE start < ? AND (end IS NULL OR end > ?)",
            (end.isoformat(), (start - MAX_INTERVAL).isoformat()),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        out = []
        for r in rows:
            s = parse_dt(r["start"])
            e = min(parse_dt(r["end"]) if r["end"] else end, s + MAX_INTERVAL)
            s, e = max(s, start), min(e, end)
            if e > s:
                out.append({**r, "start": s, "end": e})
        return out


class SavingsTracker:
    def __init__(self, ha: HAClient, config: "ConfigManager", store: SavingsStore) -> None:
        self.ha = ha
        self.config = config
        self.store = store
        self.entity_area: dict[str, str] = {}
        self.presence: dict[str, dict[str, bool]] = defaultdict(dict)  # area -> sensor -> on
        self.empty_since: dict[str, datetime] = {}
        self.last_power: dict[str, float] = {}  # power sensor -> last non-zero W
        self._task: asyncio.Task | None = None
        self.connected = False

    # ---------- topology ----------
    async def refresh_topology(self) -> None:
        areas = await self.ha.get_areas(force=True)
        now = datetime.now(timezone.utc)
        self.entity_area = {e.entity_id: a.name for a in areas for e in a.entities}
        for a in areas:
            sensors = {s.entity_id: s.state == "on" for s in a.presence_sensors()}
            self.presence[a.name] = sensors
            if sensors and not any(sensors.values()):
                last = max(s.last_changed for s in a.presence_sensors())
                self.empty_since.setdefault(a.name, last)
            else:
                self.empty_since.pop(a.name, None)
        # Close intervals whose device is back on (state may have changed while we were offline)
        states = {e.entity_id: e for a in areas for e in a.entities}
        for eid in await self.store.open_entities():
            ent = states.get(eid)
            area = self.entity_area.get(eid)
            if ent is None or ent.is_active or (area and self.presence.get(area) and any(self.presence[area].values())):
                await self.store.close_interval(eid, now)

    def area_unoccupied(self, area: str, at: datetime) -> bool:
        sensors = self.presence.get(area)
        if not sensors or any(sensors.values()):
            return False
        since = self.empty_since.get(area)
        min_empty = timedelta(minutes=self.config.settings.presence_timeout_min)
        return since is not None and at - since >= min_empty

    def power_for(self, entity_id: str, domain: str) -> float:
        s = self.config.settings
        if entity_id in s.entity_power_overrides:
            return float(s.entity_power_overrides[entity_id])
        object_id = entity_id.split(".", 1)[1]
        for candidate in (f"sensor.{object_id}_power", f"sensor.{object_id}_electric_consumption_w"):
            if candidate in self.last_power:
                return self.last_power[candidate]
        return float(s.default_power_w.get(domain, 0.0))

    # ---------- event handling ----------
    async def handle_event(self, data: dict) -> None:
        entity_id: str = data.get("entity_id", "")
        new = data.get("new_state") or {}
        old = data.get("old_state") or {}
        domain = entity_id.split(".", 1)[0]
        new_state, old_state = new.get("state"), old.get("state")
        when = parse_dt(new["last_changed"]) if new.get("last_changed") else datetime.now(timezone.utc)

        if domain == "sensor" and (new.get("attributes") or {}).get("unit_of_measurement") == "W":
            try:
                value = float(new_state)
                if value > 0:
                    self.last_power[entity_id] = value
            except (TypeError, ValueError):
                pass
            return

        area = self.entity_area.get(entity_id)
        if area is None:
            return

        if domain == "binary_sensor" and entity_id in self.presence.get(area, {}):
            was_occupied = any(self.presence[area].values())
            self.presence[area][entity_id] = new_state == "on"
            occupied = any(self.presence[area].values())
            if was_occupied and not occupied:
                self.empty_since[area] = when
            elif occupied:
                self.empty_since.pop(area, None)
                if not was_occupied:
                    for eid in await self.store.open_entities(area):
                        kwh = await self.store.close_interval(eid, when)
                        log.info("Presence back in %s: closed saving %s (%.3f kWh)", area, eid, kwh or 0)
            return

        if domain not in TRACKED_DOMAINS or new_state == old_state:
            return

        if new_state == "off" and old_state not in (None, "off", "unavailable", "unknown"):
            user_id = (new.get("context") or {}).get("user_id")
            if user_id is None and self.area_unoccupied(area, when):
                power = self.power_for(entity_id, domain)
                if power > 0 and await self.store.open_interval(entity_id, area, domain, when, power):
                    log.info("Auto-off in empty %s: %s (%.0f W) — tracking savings", area, entity_id, power)
        elif new_state not in ("off", "unavailable", "unknown"):
            kwh = await self.store.close_interval(entity_id, when)
            if kwh is not None:
                log.info("%s switched on again: saved %.3f kWh", entity_id, kwh)

    # ---------- background loop ----------
    async def run(self) -> None:
        backoff = 5
        while True:
            try:
                await self.refresh_topology()
                last_refresh = asyncio.get_running_loop().time()
                self.connected = True
                backoff = 5
                async for event in self.ha.state_changes():
                    try:
                        await self.handle_event(event)
                    except Exception:
                        log.exception("Failed to process event")
                    if asyncio.get_running_loop().time() - last_refresh > 300:
                        await self.refresh_topology()
                        last_refresh = asyncio.get_running_loop().time()
            except asyncio.CancelledError:
                raise
            except HAError as exc:
                log.warning("Savings tracker: %s; retry in %ss", exc, backoff)
            except Exception:
                log.exception("Savings tracker crashed; retry in %ss", backoff)
            self.connected = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="savings-tracker")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass


class SavingsService:
    """Builds savings reports from HA sensors (preferred) or the add-on's own SQLite log."""

    def __init__(self, ha: HAClient, config: "ConfigManager", store: SavingsStore) -> None:
        self.ha = ha
        self.config = config
        self.store = store

    async def _ha_saving_sensors(self) -> list[dict]:
        states = await self.ha.get_states()
        return [
            s
            for s in states
            if s["entity_id"].startswith("sensor.")
            and "energy_saved" in s["entity_id"]
            and (s.get("attributes") or {}).get("unit_of_measurement") in ("kWh", "Wh")
        ]

    async def build_report(self, period: str = "month", now: datetime | None = None) -> SavingsReport:
        period = period if period in PERIODS else "month"
        settings = self.config.settings
        tz = get_tz(settings)
        now = now or datetime.now(timezone.utc)
        start, end = period_bounds(period, now, tz)
        report = SavingsReport(
            period=period,
            period_label=PERIODS[period],
            start=start,
            end=end,
            currency=settings.currency,
            tariff=settings.tariff,
            source="addon_tracker",
            tz=tz,
        )

        sensors: list[dict] = []
        try:
            sensors = await self._ha_saving_sensors()
        except HAError as exc:
            log.warning("Cannot read HA savings sensors: %s", exc)

        if sensors:
            report.source = "ha_sensors"
            await self._fill_from_sensors(report, sensors, tz)
        else:
            for iv in await self.store.intervals(start, end):
                kwh = _kwh(iv["power_w"], iv["start"], iv["end"])
                report.by_area[iv["area"]] = report.by_area.get(iv["area"], 0.0) + kwh
                report.by_domain[iv["domain"]] = report.by_domain.get(iv["domain"], 0.0) + kwh
                # split across local days
                cur = iv["start"]
                while cur < iv["end"]:
                    local = cur.astimezone(tz)
                    next_midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    seg_end = min(iv["end"], next_midnight.astimezone(timezone.utc))
                    d = local.date()
                    report.by_day[d] = report.by_day.get(d, 0.0) + _kwh(iv["power_w"], cur, seg_end)
                    cur = seg_end
                report.events += 1
        return report

    async def _fill_from_sensors(self, report: SavingsReport, sensors: list[dict], tz) -> None:
        try:
            areas = await self.ha.get_areas()
            entity_area = {e.entity_id: a.name for a in areas for e in a.entities}
        except HAError:
            entity_area = {}
        ids = [s["entity_id"] for s in sensors]
        units = {s["entity_id"]: s["attributes"].get("unit_of_measurement") for s in sensors}
        history = await self.ha.get_history(ids, report.start, report.end)
        for eid, points in history.items():
            factor = 0.001 if units.get(eid) == "Wh" else 1.0
            area = entity_area.get(eid, NO_AREA)
            prev: float | None = None
            for p in points:
                try:
                    value = float(p["state"])
                except (TypeError, ValueError, KeyError):
                    continue
                if prev is not None:
                    delta = value - prev if value >= prev else value  # handle counter reset
                    if delta > 0:
                        d = parse_dt(p["last_changed"]).astimezone(tz).date()
                        kwh = delta * factor
                        report.by_area[area] = report.by_area.get(area, 0.0) + kwh
                        report.by_day[d] = report.by_day.get(d, 0.0) + kwh
                prev = value
