"""aiogram 3 bot: whitelist middleware, commands, text/voice → Gemini, hot restart."""

from __future__ import annotations

import asyncio
import io
import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatAction
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BufferedInputFile, Message, TelegramObject, User

from .config_manager import ConfigManager, Settings
from .gemini_agent import GeminiAgent, GeminiUnavailable
from .ha_client import HAError
from .savings_tracker import PERIODS
from .tools import ToolContext, get_home_status, get_savings_report

log = logging.getLogger(__name__)

TG_LIMIT = 4000
MAX_MEDIA_BYTES = 15 * 1024 * 1024  # stays under Gemini's 20 MB inline request limit
HELP = (
    "Я ассистент умного дома. Пишите, отправляйте голосовые или кружочки обычным языком:\n"
    "• «Что сейчас включено дома?»\n"
    "• «Выключи свет в зале и поставь кондиционер в спальне на 23»\n"
    "• «Сколько сэкономили за месяц?»\n\n"
    "Команды: /status — сводка, /report [today|week|month|year] — отчёт об экономии, /reset — забыть контекст."
)


class WhitelistMiddleware(BaseMiddleware):
    """Drops updates from users that are not in the whitelist *before* any LLM call."""

    def __init__(self, config: ConfigManager) -> None:
        self.config = config

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user: User | None = data.get("event_from_user")
        if user is None or not self.config.settings.is_allowed(user.id):
            log.warning("Rejected update from unauthorized user %s (%s)", user.id if user else "?", user.full_name if user else "")
            if isinstance(event, Message) and user is not None:
                await event.answer(
                    f"⛔ Доступ запрещён.\nВаш Telegram ID: {user.id}\n"
                    "Попросите администратора добавить его в список доступа аддона."
                )
            return None
        return await handler(event, data)


def split_text(text: str, limit: int = TG_LIMIT) -> list[str]:
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut if cut > limit // 2 else limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


def format_status(data: dict) -> str:
    if "error" in data:
        msg = f"⚠️ {data['error']}"
        if data.get("candidates"):
            msg += "\nДоступные комнаты: " + ", ".join(data["candidates"])
        return msg
    lines = [f"🏠 {data['scope'].capitalize()}: активных устройств — {data['active_devices_total']}"]
    for a in data["areas"]:
        head = f"\n📍 {a['area']}"
        if a.get("room_temperature") is not None:
            head += f" · {a['room_temperature']} °C"
        if a["recent_motion"]:
            head += " · 🚶 движение"
        lines.append(head)
        for d in a["active_devices"]:
            extra = ""
            if d.get("target_temperature") is not None:
                extra = f" → {d['target_temperature']} °C"
            elif d.get("brightness_pct") is not None:
                extra = f" ({d['brightness_pct']}%)"
            lines.append(f"  • {d['name']}: {d['state']}{extra}")
    if data.get("quiet_areas"):
        lines.append("\n💤 Тихо: " + ", ".join(data["quiet_areas"]))
    return "\n".join(lines)


class BotRunner:
    def __init__(self, config: ConfigManager, agent: GeminiAgent, ctx_factory: Callable[[], ToolContext]) -> None:
        self.config = config
        self.agent = agent
        self.ctx_factory = ctx_factory
        self.bot: Bot | None = None
        self.dp: Dispatcher | None = None
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self.status = "stopped"

    # ---------- lifecycle ----------
    @staticmethod
    def make_bot(settings: Settings) -> Bot:
        session = AiohttpSession(proxy=settings.proxy_url) if settings.proxy_url else AiohttpSession()
        return Bot(token=settings.telegram_token, session=session)

    def _build_dispatcher(self) -> Dispatcher:
        dp = Dispatcher()
        router = Router()
        router.message.outer_middleware(WhitelistMiddleware(self.config))

        @router.message(CommandStart())
        async def start(message: Message) -> None:
            await message.answer(HELP)

        @router.message(Command("reset"))
        async def reset(message: Message) -> None:
            self.agent.reset(message.from_user.id)
            await message.answer("Контекст разговора очищен.")

        @router.message(Command("status"))
        async def status(message: Message, command: CommandObject) -> None:
            data = await get_home_status(self.ctx_factory(), command.args)
            for chunk in split_text(format_status(data)):
                await message.answer(chunk)

        @router.message(Command("report"))
        async def report(message: Message, command: CommandObject) -> None:
            period = (command.args or "month").strip().lower()
            if period not in PERIODS:
                period = "month"
            await message.bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_PHOTO)
            ctx = self.ctx_factory()
            data = await get_savings_report(ctx, period)
            if "error" in data:
                await message.answer(f"⚠️ {data['error']}")
            await self._send_photos(message, ctx)

        @router.message(F.voice | F.audio | F.video_note)
        async def voice(message: Message) -> None:
            media = message.voice or message.audio or message.video_note
            if media.file_size and media.file_size > MAX_MEDIA_BYTES:
                await message.answer("Слишком длинная запись.")
                return
            buf = io.BytesIO()
            await message.bot.download(media, destination=buf)
            default_mime = "video/mp4" if message.video_note else "audio/ogg"
            mime = getattr(media, "mime_type", None) or default_mime
            await self._ask(message, text=message.caption, media=buf.getvalue(), mime=mime)

        @router.message(F.text)
        async def text(message: Message) -> None:
            await self._ask(message, text=message.text)

        @router.message()
        async def other(message: Message) -> None:
            await message.answer("Я понимаю текст, голосовые и видеосообщения (кружочки).")

        dp.include_router(router)
        return dp

    async def _send_photos(self, message: Message, ctx: ToolContext) -> None:
        for i, (png, caption) in enumerate(ctx.pending_photos):
            await message.answer_photo(BufferedInputFile(png, filename=f"savings_{i}.png"), caption=caption[:1000])
        ctx.pending_photos.clear()

    async def _ask(self, message: Message, text: str | None, media: bytes | None = None, mime: str = "audio/ogg") -> None:
        typing = asyncio.create_task(self._keep_typing(message))
        try:
            if media is not None:
                transcript = await self.agent.transcribe(media, mime)
                if not transcript:
                    await message.answer("🎤 Не удалось разобрать речь. Повторите или напишите текстом.")
                    return
                await message.answer(f"🎤 «{transcript[:TG_LIMIT - 10]}»")
                text = f"{text}\n{transcript}" if text else transcript
            answer, ctx = await self.agent.ask(message.from_user.id, text=text or "")
        except GeminiUnavailable as exc:
            answer, ctx = f"⚠️ {exc}", None
        except HAError as exc:
            answer, ctx = f"⚠️ Home Assistant: {exc}", None
        except Exception:
            log.exception("Failed to process message")
            answer, ctx = "⚠️ Внутренняя ошибка. Подробности — в журнале аддона.", None
        finally:
            typing.cancel()
        if ctx is not None:
            await self._send_photos(message, ctx)
        for chunk in split_text(answer):
            await message.answer(chunk)

    @staticmethod
    async def _keep_typing(message: Message) -> None:
        try:
            while True:
                await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)
                await asyncio.sleep(4.5)
        except asyncio.CancelledError:
            pass
        except Exception:  # typing indicator is best-effort
            pass

    async def start(self) -> None:
        async with self._lock:
            await self._stop_locked()
            settings = self.config.settings
            if not settings.telegram_token:
                self.status = "no_token"
                log.info("Telegram token is not set; bot is idle")
                return
            self.bot = self.make_bot(settings)
            self.dp = self._build_dispatcher()
            self._task = asyncio.create_task(self._poll(self.bot, self.dp), name="telegram-polling")

    async def _poll(self, bot: Bot, dp: Dispatcher) -> None:
        backoff = 5
        while True:
            try:
                me = await bot.get_me()
                self.status = f"running as @{me.username}"
                log.info("Telegram bot @%s started (long polling)", me.username)
                await bot.delete_webhook(drop_pending_updates=False)
                await dp.start_polling(bot, handle_signals=False, close_bot_session=False)
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.status = f"error: {exc.__class__.__name__}"
                log.error("Telegram polling failed: %s; retry in %ss", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)

    async def _stop_locked(self) -> None:
        if self.dp is not None:
            try:
                await self.dp.stop_polling()
            except RuntimeError:
                pass  # polling was not started
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if self.bot is not None:
            await self.bot.session.close()
        self.bot, self.dp, self._task = None, None, None
        self.status = "stopped"

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked()


async def check_telegram(settings: Settings) -> dict[str, Any]:
    if not settings.telegram_token:
        return {"ok": False, "error": "Токен не задан"}
    bot = BotRunner.make_bot(settings)
    try:
        me = await asyncio.wait_for(bot.get_me(), timeout=20)
        return {"ok": True, "username": me.username, "id": me.id, "name": me.full_name}
    except Exception as exc:
        return {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}
    finally:
        await bot.session.close()
