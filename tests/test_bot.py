from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from aiogram.types import Chat, Message, User

from app.bot import WhitelistMiddleware, format_status, split_text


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
