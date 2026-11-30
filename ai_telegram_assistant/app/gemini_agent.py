"""Google Gemini client and the manual function-calling loop."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from datetime import datetime
from typing import Any, Callable

try:  # google-genai >= 2 ships with httpx2 (drop-in fork of httpx)
    import httpx2 as httpx
except ImportError:  # pragma: no cover - older SDKs use httpx
    import httpx
from google import genai
from google.genai import errors, types

from .config_manager import Settings
from .ha_client import CONTROLLABLE_DOMAINS, HAError
from .savings_tracker import PERIODS, get_tz
from .tools import ACTIONS, HVAC_MODES, ToolContext, execute_tool

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 5
# 429 (quota) / 503 (high demand): don't retry the same model, switch to fallback and rest it
OVERLOAD_CODES = (429, 503)
MODEL_COOLDOWN = 60  # seconds
HISTORY_TURNS = 10
ALL_HOUSE = "весь дом"

SYSTEM_PROMPT = """Ты — голосовой и текстовый ассистент умного дома на базе Home Assistant.
Текущее время: {now}.
Комнаты (зоны) этого дома: {areas}.

Правила:
- Любые сведения о состоянии дома получай ТОЛЬКО через инструменты, управляй устройствами ТОЛЬКО через инструменты.
- Не выдумывай устройства, комнаты, числа и суммы. Не считай сам — бери цифры из ответов инструментов.
- Если в запросе несколько действий («выключи свет в зале и поставь кондиционер в спальне на 23»),
  вызывай нужные инструменты параллельно, по одному вызову на комнату/тип устройств.
- Сопоставляй разговорные названия с комнатами из списка («зал» → гостиная и т.п.).
  Если инструмент вернул error и candidates — коротко уточни у пользователя, какую комнату он имел в виду.
- Сообщай только о фактически выполненном (поле devices/state в ответе инструмента). Ошибки объясняй просто.
- После get_savings_report картинка-дашборд уже отправлена — дай 1–2 предложения с главными цифрами.
- Голосовые сообщения приходят как автоматическая расшифровка: учитывай возможные ошибки распознавания
  (похожие по звучанию слова, названия комнат).
- Отвечай кратко, дружелюбно, на языке пользователя (по умолчанию — русский). Без Markdown-таблиц.
"""


NO_SPEECH = "[нет речи]"
TRANSCRIBE_PROMPT = (
    "Дословно расшифруй речь из этой записи на языке оригинала. "
    "Верни только расшифровку: без пояснений, кавычек и форматирования. "
    f"Если речи нет или она неразборчива — ответь ровно: {NO_SPEECH}"
)


def build_tools(area_names: list[str]) -> types.Tool:
    area_schema: dict[str, Any] = {"type": "STRING", "description": "Название комнаты из списка или «весь дом»"}
    if area_names:
        area_schema["enum"] = [*area_names, ALL_HOUSE]
    return types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="get_home_status",
                description=(
                    "Сводка состояния всего дома или одной комнаты: включённые устройства (свет, климат, розетки, "
                    "медиа, шторы), температура, было ли недавно движение/присутствие."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "area": {**area_schema, "description": "Комната. Не указывай для всего дома."},
                    },
                },
            ),
            types.FunctionDeclaration(
                name="control_devices",
                description=(
                    "Управление устройствами одного типа в комнате (или во всём доме): включить/выключить, "
                    "задать температуру кондиционеру, яркость света, режим климата, открыть/закрыть шторы."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "area": area_schema,
                        "domain": {
                            "type": "STRING",
                            "enum": list(CONTROLLABLE_DOMAINS),
                            "description": "light=свет, climate=кондиционер/отопление, switch=розетки/реле, "
                            "fan=вентилятор, cover=шторы/жалюзи, media_player=ТВ/колонки",
                        },
                        "action": {"type": "STRING", "enum": list(ACTIONS)},
                        "value": {
                            "type": "STRING",
                            "description": "Для set_temperature — градусы (например «23»), для set_brightness — "
                            f"проценты 0–100, для set_hvac_mode — один из {', '.join(HVAC_MODES)}",
                        },
                        "device": {
                            "type": "STRING",
                            "description": "Необязательно: часть имени конкретного устройства (например «торшер»)",
                        },
                    },
                    "required": ["area", "domain", "action"],
                },
            ),
            types.FunctionDeclaration(
                name="get_savings_report",
                description=(
                    "Отчёт об экономии электроэнергии благодаря датчикам присутствия: сумма в валюте, кВт·ч, "
                    "разбивка по комнатам. Автоматически отправляет пользователю PNG-дашборд."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "period": {
                            "type": "STRING",
                            "enum": list(PERIODS),
                            "description": "today, week (7 дней), month (30 дней), year",
                        }
                    },
                },
            ),
        ]
    )


class GeminiUnavailable(Exception):
    pass


class GeminiAgent:
    def __init__(self, ctx_factory: Callable[[], ToolContext]) -> None:
        self.ctx_factory = ctx_factory
        self.client: genai.Client | None = None
        self.settings: Settings | None = None
        self.history: dict[int, list[types.Content]] = defaultdict(list)
        self._locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._httpx: httpx.AsyncClient | None = None
        self._cooldown_until: dict[str, float] = {}

    # ---------- configuration ----------
    def configure(self, settings: Settings) -> None:
        self.settings = settings
        old_httpx = self._httpx
        self._httpx = None
        if not settings.gemini_api_key:
            self.client = None
        else:
            http_options = None
            if settings.proxy_url:
                self._httpx = httpx.AsyncClient(proxy=settings.proxy_url, timeout=90)
                http_options = types.HttpOptions(httpx_async_client=self._httpx)
            self.client = genai.Client(api_key=settings.gemini_api_key, http_options=http_options)
        if old_httpx is not None:
            asyncio.get_event_loop().create_task(old_httpx.aclose())
        log.info("Gemini configured: model=%s, proxy=%s", settings.model, "yes" if settings.proxy_url else "no")

    def reset(self, user_id: int) -> None:
        self.history.pop(user_id, None)

    # ---------- low level ----------
    async def _generate(self, model: str, contents: list[types.Content], config: types.GenerateContentConfig):
        if self.client is None:
            raise GeminiUnavailable("Gemini API key не задан в настройках аддона")
        delays = [2, 5]
        models = [model]
        if self.settings and self.settings.fallback_model and self.settings.fallback_model != model:
            models.append(self.settings.fallback_model)
        now = time.monotonic()
        available = [m for m in models if self._cooldown_until.get(m, 0) <= now]
        if not available:
            wait = int(min(self._cooldown_until[m] for m in models) - now) + 1
            raise GeminiUnavailable(f"Gemini сейчас перегружен. Попробуйте через {wait} с.")
        if available[0] != model:
            log.info("Gemini %s is cooling down after overload, using %s", model, available[0])
        last_exc: Exception | None = None
        for m in available:
            for attempt in range(len(delays) + 1):
                try:
                    return await self.client.aio.models.generate_content(model=m, contents=contents, config=config)
                except errors.APIError as exc:
                    last_exc = exc
                    log.warning("Gemini %s error %s (attempt %d): %s", m, exc.code, attempt + 1, exc.message)
                    if exc.code == 404:
                        break  # unknown model → try fallback
                    if exc.code in OVERLOAD_CODES:
                        # Retrying an overloaded / out-of-quota model only adds load: skip it for a while
                        self._cooldown_until[m] = time.monotonic() + MODEL_COOLDOWN
                        break
                    if exc.code not in (500, 502, 504):
                        raise GeminiUnavailable(_explain(exc)) from exc
                    if attempt < len(delays):
                        await asyncio.sleep(delays[attempt])
                except (httpx.HTTPError, asyncio.TimeoutError, OSError) as exc:
                    last_exc = exc
                    log.warning("Gemini network error (attempt %d): %s", attempt + 1, exc)
                    if attempt < len(delays):
                        await asyncio.sleep(delays[attempt])
        if isinstance(last_exc, errors.APIError):
            raise GeminiUnavailable(_explain(last_exc)) from last_exc
        raise GeminiUnavailable("Нет связи с Gemini API. Проверьте интернет или прокси.") from last_exc

    async def ping(self) -> str:
        assert self.settings
        resp = await self._generate(
            self.settings.model,
            [types.Content(role="user", parts=[types.Part(text="Ответь одним словом: pong")])],
            types.GenerateContentConfig(max_output_tokens=200),
        )
        return (resp.text or "").strip() or "(пустой ответ)"

    async def list_models(self) -> list[str]:
        if self.client is None:
            raise GeminiUnavailable("Gemini API key не задан")
        names = []
        pager = await self.client.aio.models.list()
        async for m in pager:
            actions = getattr(m, "supported_actions", None) or []
            name = (m.name or "").removeprefix("models/")
            if "gemini" in name and (not actions or "generateContent" in actions):
                names.append(name)
        return sorted(set(names))

    async def transcribe(self, media: bytes, mime_type: str) -> str:
        """Verbatim transcript of a voice / audio / video note. Empty string if there is no speech."""
        assert self.settings
        resp = await self._generate(
            self.settings.model,
            [types.Content(role="user", parts=[
                types.Part.from_bytes(data=media, mime_type=mime_type),
                types.Part(text=TRANSCRIBE_PROMPT),
            ])],
            types.GenerateContentConfig(temperature=0),
        )
        text = (resp.text or "").strip().strip("«»\"").strip()
        return "" if text == NO_SPEECH else text

    # ---------- conversation ----------
    async def ask(self, user_id: int, text: str) -> tuple[str, ToolContext]:
        assert self.settings
        ctx = self.ctx_factory()
        async with self._locks[user_id]:
            try:
                area_names = [a.name for a in await ctx.ha.get_areas()]
                areas_text = ", ".join(area_names) if area_names else "(в Home Assistant не создано ни одной зоны)"
            except HAError as exc:
                log.warning("Cannot load areas for prompt: %s", exc)
                area_names, areas_text = [], "(Home Assistant сейчас недоступен)"

            now = datetime.now(get_tz(self.settings)).strftime("%Y-%m-%d %H:%M, %A")
            config = types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT.format(now=now, areas=areas_text),
                tools=[build_tools(area_names)],
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                temperature=0.3,
            )

            user_msg = types.Content(role="user", parts=[types.Part(text=text)])

            history = self.history[user_id]
            contents = [*history, user_msg]
            answer = ""
            for _round in range(MAX_TOOL_ROUNDS):
                resp = await self._generate(self.settings.model, contents, config)
                candidate = resp.candidates[0] if resp.candidates else None
                if candidate is None or candidate.content is None:
                    answer = "Модель не вернула ответ (возможно, сработал фильтр безопасности). Переформулируйте запрос."
                    break
                contents.append(candidate.content)
                calls = resp.function_calls or []
                if not calls:
                    answer = (resp.text or "").strip()
                    break
                results = await asyncio.gather(*(execute_tool(ctx, c.name, dict(c.args or {})) for c in calls))
                contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_function_response(name=c.name, response={"result": r})
                            for c, r in zip(calls, results)
                        ],
                    )
                )
            else:
                answer = "Не удалось завершить запрос за разумное число шагов. Попробуйте сформулировать проще."

            if not answer:
                answer = "Готово." if ctx.pending_photos else "Не получилось сформулировать ответ."

            self.history[user_id] = _trim_history(contents, HISTORY_TURNS)
            return answer, ctx


def _is_user_text(c: types.Content) -> bool:
    return c.role == "user" and any(p.text for p in (c.parts or [])) and not any(
        p.function_response for p in (c.parts or [])
    )


def _trim_history(contents: list[types.Content], turns: int) -> list[types.Content]:
    """Keep the last `turns` user turns, always starting at a plain user message."""
    starts = [i for i, c in enumerate(contents) if _is_user_text(c)]
    if len(starts) <= turns:
        return contents
    return contents[starts[-turns]:]


def _explain(exc: errors.APIError) -> str:
    if exc.code in (401, 403):
        return "Gemini отклонил API-ключ (проверьте ключ в настройках аддона)."
    if exc.code == 429:
        return "Превышена бесплатная квота Gemini. Попробуйте через минуту."
    if exc.code == 503:
        return "Gemini сейчас перегружен. Попробуйте через минуту."
    if exc.code == 404:
        return "Модель Gemini не найдена. Выберите другую модель в настройках аддона."
    if exc.code == 400 and "location" in (exc.message or "").lower():
        return "Gemini недоступен из этого региона — укажите прокси в настройках аддона."
    return f"Ошибка Gemini API ({exc.code}): {exc.message}"
