from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from aiogram import Bot
from aiogram.types import Chat, Message, Update, User, VideoNote, Voice

from app.bot import MAX_MEDIA_BYTES, BotRunner, WhitelistMiddleware, format_status, split_text
from app.gemini_agent import GeminiUnavailable
from app.tools import ToolContext


def make_message(user_id):
    return Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=user_id, type="private"),
        from_user=User(id=user_id, is_bot=False, first_name="T"),
        text="привет",
    )


async def test_whitelist_blocks_before_handler(config):
    await config.update({"whitelist": [{"id": 1, "name": "Owner"}]})
    mw = WhitelistMiddleware(config)
    handler = AsyncMock(return_value="handled")
    with patch.object(Message, "answer", AsyncMock()) as answer:
        msg = make_message(2)
        assert await mw(handler, msg, {"event_from_user": msg.from_user}) is None
        handler.assert_not_called()
        assert "2" in answer.call_args.args[0]
        msg = make_message(1)
        assert await mw(handler, msg, {"event_from_user": msg.from_user}) == "handled"


def test_split_text():
    text = ("строка\n" * 1000).strip()
    chunks = split_text(text, 100)
    assert all(len(c) <= 100 for c in chunks)
    assert "\n".join(chunks).replace("\n", "") == text.replace("\n", "")
    assert split_text("x" * 250, 100) == ["x" * 100, "x" * 100, "x" * 50]


def test_format_status():
    data = {
        "scope": "весь дом",
        "active_devices_total": 2,
        "areas": [
            {
                "area": "Гостиная",
                "room_temperature": 24.5,
                "recent_motion": True,
                "active_devices": [{"name": "Люстра", "state": "on", "brightness_pct": 100}],
            }
        ],
        "quiet_areas": ["Кухня"],
    }
    out = format_status(data)
    assert "Гостиная · 24.5 °C" in out and "Люстра: on (100%)" in out and "Кухня" in out
    assert "Доступные комнаты: А, Б" in format_status({"error": "нет", "candidates": ["А", "Б"]})


class FakeAgent:
    def __init__(self, transcript="выключи свет в зале"):
        self.transcript = transcript
        self.transcribed = []
        self.asked = []

    async def transcribe(self, media, mime_type):
        self.transcribed.append((media, mime_type))
        return self.transcript

    async def ask(self, user_id, text):
        self.asked.append((user_id, text))
        return "Готово", ToolContext(ha=None, savings=None)


@pytest.fixture
async def run_update(config):
    await config.update({"whitelist": [{"id": 1, "name": "Owner"}]})

    async def run(agent, **message_fields):
        runner = BotRunner(config, agent, lambda: None)
        dp = runner._build_dispatcher()
        bot = Bot(token="123:abc")

        async def download(file, destination):
            destination.write(b"MEDIA")

        msg = Message(
            message_id=1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=1, type="private"),
            from_user=User(id=1, is_bot=False, first_name="T"),
            **message_fields,
        )
        with patch.object(Bot, "download", side_effect=download), \
                patch.object(Bot, "send_chat_action", AsyncMock()), \
                patch.object(Message, "answer", AsyncMock()) as answer:
            await dp.feed_update(bot, Update(update_id=1, message=msg))
        await bot.session.close()
        return [c.args[0] for c in answer.call_args_list]

    return run


async def test_voice_is_transcribed_echoed_and_asked(run_update):
    agent = FakeAgent()
    replies = await run_update(agent, voice=Voice(file_id="v", file_unique_id="v", duration=2))
    assert agent.transcribed == [(b"MEDIA", "audio/ogg")]
    assert agent.asked == [(1, "выключи свет в зале")]
    assert replies == ["🎤 «выключи свет в зале»", "Готово"]


async def test_voice_caption_is_prepended(run_update):
    agent = FakeAgent()
    await run_update(agent, voice=Voice(file_id="v", file_unique_id="v", duration=2), caption="Кухня")
    assert agent.asked == [(1, "Кухня\nвыключи свет в зале")]


async def test_video_note_is_handled(run_update):
    agent = FakeAgent()
    replies = await run_update(agent, video_note=VideoNote(file_id="n", file_unique_id="n", length=240, duration=3))
    assert agent.transcribed == [(b"MEDIA", "video/mp4")]
    assert replies[-1] == "Готово"


async def test_unrecognized_speech_does_not_reach_agent(run_update):
    agent = FakeAgent(transcript="")
    replies = await run_update(agent, voice=Voice(file_id="v", file_unique_id="v", duration=2))
    assert agent.asked == []
    assert "Не удалось разобрать" in replies[0]


async def test_too_large_media_is_rejected(run_update):
    agent = FakeAgent()
    big = Voice(file_id="v", file_unique_id="v", duration=600, file_size=MAX_MEDIA_BYTES + 1)
    replies = await run_update(agent, voice=big)
    assert agent.transcribed == [] and "Слишком длинная" in replies[0]


async def test_transcription_error_is_reported(run_update):
    agent = FakeAgent()

    async def boom(media, mime_type):
        raise GeminiUnavailable("Gemini сейчас перегружен")

    agent.transcribe = boom
    replies = await run_update(agent, voice=Voice(file_id="v", file_unique_id="v", duration=2))
    assert replies == ["⚠️ Gemini сейчас перегружен"] and agent.asked == []
