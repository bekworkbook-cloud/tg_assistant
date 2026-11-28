"""Deterministic Python tools called by Gemini. They return facts; the model only phrases them."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from .dashboard_gen import fmt_money, fmt_num, render_dashboard
from .ha_client import CONTROLLABLE_DOMAINS, DOMAIN_RU, Area, Entity, HAClient, HAError, resolve_area
from .savings_tracker import PERIODS, SavingsService

log = logging.getLogger(__name__)

ALL_AREAS = {"all", "*", "весь дом", "дом", "везде", "все", "everywhere", "house", "home"}
ACTIONS = ("turn_on", "turn_off", "set_temperature", "set_brightness", "set_hvac_mode", "open", "close")
HVAC_MODES = ("off", "cool", "heat", "heat_cool", "auto", "dry", "fan_only")


@dataclass
class ToolContext:
    ha: HAClient
    savings: SavingsService
    motion_window_min: int = 20
    pending_photos: list[tuple[bytes, str]] = field(default_factory=list)


def _entity_brief(e: Entity) -> dict[str, Any]:
    d: dict[str, Any] = {"name": e.name, "entity_id": e.entity_id, "type": DOMAIN_RU.get(e.domain, e.domain), "state": e.state}
    if e.domain == "climate":
        if e.temperature is not None:
            d["target_temperature"] = e.temperature
        if e.current_temperature is not None:
            d["current_temperature"] = e.current_temperature
    if e.domain == "light" and e.brightness is not None:
        d["brightness_pct"] = round(e.brightness / 255 * 100)
    return d


async def _resolve(ctx: ToolContext, area: str | None) -> tuple[list[Area], dict | None]:
    areas = await ctx.ha.get_areas()
    if not area or area.strip().casefold() in ALL_AREAS:
        return areas, None
    found, candidates = resolve_area(area, areas)
    if found is None:
        return [], {
            "error": f"Комната «{area}» не найдена или неоднозначна",
            "candidates": candidates,
        }
    return [found], None


async def get_home_status(ctx: ToolContext, area: str | None = None) -> dict[str, Any]:
    try:
        areas, err = await _resolve(ctx, area)
    except HAError as exc:
        return {"error": str(exc)}
    if err:
        return err
    result_areas = []
    quiet = []
    for a in areas:
        active = a.active_devices()
        motion = a.recent_motion(ctx.motion_window_min)
        if not active and not motion and len(areas) > 1:
            quiet.append(a.name)
            continue
        entry: dict[str, Any] = {
            "area": a.name,
            "active_devices": [_entity_brief(e) for e in active],
            "recent_motion": motion,
            "occupied_now": a.occupied(),
        }
        temps = [e.current_temperature for e in a.by_domain("climate") if e.current_temperature is not None]
        temps += [
            float(e.state)
            for e in a.entities
            if e.domain == "sensor" and e.device_class == "temperature" and _is_number(e.state)
        ]
        if temps:
            entry["room_temperature"] = round(sum(temps) / len(temps), 1)
        result_areas.append(entry)
    lights_rooms = sum(1 for a in areas if any(e.domain == "light" for e in a.active_devices()))
    return {
        "scope": "весь дом" if len(areas) > 1 or not area else areas[0].name,
        "motion_window_minutes": ctx.motion_window_min,
        "areas": result_areas,
        "quiet_areas": quiet,
        "rooms_with_lights_on": lights_rooms,
        "active_devices_total": sum(len(a.active_devices()) for a in areas),
    }


def _is_number(v: str) -> bool:
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def _plan_call(domain: str, action: str, value: Any, entity: Entity) -> tuple[str, dict[str, Any]] | str:
    """Return (service, extra_data) or an error message."""
    if action == "turn_on":
        if domain == "cover":
            return "open_cover", {}
        return "turn_on", {}
    if action == "turn_off":
        if domain == "cover":
            return "close_cover", {}
        return "turn_off", {}
    if action == "open":
        return ("open_cover", {}) if domain == "cover" else "open доступно только для штор/жалюзи (cover)"
    if action == "close":
        return ("close_cover", {}) if domain == "cover" else "close доступно только для штор/жалюзи (cover)"
    if action == "set_temperature":
        if domain != "climate":
            return "Температуру можно задать только для climate"
        try:
            t = float(value)
        except (TypeError, ValueError):
            return "Не указана температура"
        if not 10 <= t <= 35:
            return "Температура должна быть в диапазоне 10–35 °C"
        return "set_temperature", {"temperature": t}
    if action == "set_brightness":
        if domain != "light":
            return "Яркость можно задать только для света"
        try:
            pct = int(float(value))
        except (TypeError, ValueError):
            return "Не указана яркость"
        if not 0 <= pct <= 100:
            return "Яркость должна быть 0–100 %"
        return ("turn_off", {}) if pct == 0 else ("turn_on", {"brightness_pct": pct})
    if action == "set_hvac_mode":
        if domain != "climate":
            return "Режим можно задать только для climate"
        mode = str(value or "").lower()
        allowed = entity.hvac_modes or list(HVAC_MODES)
        if mode not in allowed:
            return f"Режим «{mode}» не поддерживается, доступно: {', '.join(allowed)}"
        return "set_hvac_mode", {"hvac_mode": mode}
    return f"Неизвестное действие {action}"


async def control_devices(
    ctx: ToolContext,
    area: str,
    domain: str,
    action: str,
    value: Any = None,
    device: str | None = None,
) -> dict[str, Any]:
    if domain not in CONTROLLABLE_DOMAINS:
        return {"error": f"Домен {domain} не поддерживается", "supported": list(CONTROLLABLE_DOMAINS)}
    if action not in ACTIONS:
        return {"error": f"Действие {action} не поддерживается", "supported": list(ACTIONS)}
    try:
        areas, err = await _resolve(ctx, area)
    except HAError as exc:
        return {"error": str(exc)}
    if err:
        return err

    targets = [e for a in areas for e in a.by_domain(domain) if e.state != "unavailable"]
    if device:
        q = device.casefold()
        named = [e for e in targets if q in e.name.casefold() or q in e.entity_id.casefold()]
        if named:
            targets = named
        else:
            return {
                "error": f"Устройство «{device}» не найдено",
                "available": [e.name for e in targets],
            }
    if not targets:
        return {
            "ok": False,
            "error": f"В зоне «{area}» нет устройств типа «{DOMAIN_RU.get(domain, domain)}»",
            "area": ", ".join(a.name for a in areas),
        }

    results = []
    errors = []
    area_of = {e.entity_id: a.name for a in areas for e in a.entities}
    for e in targets:
        plan = _plan_call(domain, action, value, e)
        if isinstance(plan, str):
            return {"ok": False, "error": plan}
        service, extra = plan
        try:
            await ctx.ha.call_service(domain, service, {"entity_id": e.entity_id, **extra})
        except HAError as exc:
            # Some climate integrations lack climate.turn_on: fall back to an hvac mode
            if domain == "climate" and service == "turn_on" and e.hvac_modes:
                mode = next((m for m in ("cool", "heat_cool", "auto", "heat") if m in e.hvac_modes), None)
                if mode:
                    try:
                        await ctx.ha.call_service(domain, "set_hvac_mode", {"entity_id": e.entity_id, "hvac_mode": mode})
                        results.append(e.entity_id)
                        continue
                    except HAError as exc2:
                        exc = exc2
            errors.append({"device": e.name, "error": str(exc)})
            continue
        results.append(e.entity_id)

    # Read back the real states to confirm what actually happened
    await asyncio.sleep(0.5)
    confirmed = []
    for eid in results:
        try:
            st = await ctx.ha.get_state(eid)
        except HAError:
            st = None
        name = next((t.name for t in targets if t.entity_id == eid), eid)
        item: dict[str, Any] = {"device": name, "area": area_of.get(eid), "state": st["state"] if st else "unknown"}
        if st and domain == "climate":
            item["target_temperature"] = st.get("attributes", {}).get("temperature")
        if st and domain == "light" and st.get("attributes", {}).get("brightness") is not None:
            item["brightness_pct"] = round(st["attributes"]["brightness"] / 255 * 100)
        confirmed.append(item)
    return {
        "ok": not errors,
        "action": action,
        "domain": domain,
        "value": value,
        "devices": confirmed,
        "errors": errors,
    }


async def get_savings_report(ctx: ToolContext, period: str = "month") -> dict[str, Any]:
    period = period if period in PERIODS else "month"
    try:
        report = await ctx.savings.build_report(period)
    except Exception as exc:
        log.exception("Savings report failed")
        return {"error": f"Не удалось построить отчёт: {exc}"}
    png = await asyncio.to_thread(render_dashboard, report)
    if report.tariff > 0:
        caption = f"Экономия {report.period_label}: {fmt_money(report.total_money, report.currency)} ({fmt_num(report.total_kwh, 2)} кВт·ч)"
    else:
        caption = f"Экономия {report.period_label}: {fmt_num(report.total_kwh, 2)} кВт·ч"
    ctx.pending_photos.append((png, caption))
    data = report.as_dict()
    data.pop("by_day", None)
    data["dashboard_image"] = "PNG-дашборд уже отправлен пользователю отдельным сообщением"
    return data


TOOLS = {
    "get_home_status": get_home_status,
    "control_devices": control_devices,
    "get_savings_report": get_savings_report,
}


async def execute_tool(ctx: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    fn = TOOLS.get(name)
    if fn is None:
        return {"error": f"Unknown tool {name}"}
    log.info("Tool %s(%s)", name, args)
    try:
        return await fn(ctx, **(args or {}))
    except TypeError as exc:
        return {"error": f"Неверные аргументы: {exc}"}
    except Exception as exc:
        log.exception("Tool %s failed", name)
        return {"error": f"Ошибка инструмента: {exc}"}
