from types import SimpleNamespace

import pytest
from google.genai import errors, types

from app import gemini_agent
from app.config_manager import Settings
from app.gemini_agent import GeminiAgent, GeminiUnavailable, _trim_history, build_tools
from app.savings_tracker import SavingsService, SavingsStore
from app.tools import ToolContext


def fc_response(*calls):
    parts = [types.Part(function_call=types.FunctionCall(name=n, args=a)) for n, a in calls]
    return types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(role="model", parts=parts))])


def text_response(text):
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part(text=text)]))]
    )


class FakeModels:
    def __init__(self, script):
        self.script = list(script)
        self.requests = []

    async def generate_content(self, model, contents, config):
        self.requests.append((model, list(contents), config))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    async def _sleep(_):
        return None

    monkeypatch.setattr(gemini_agent.asyncio, "sleep", _sleep)
    from app import tools

    monkeypatch.setattr(tools.asyncio, "sleep", _sleep)


@pytest.fixture
async def make_agent(fake_ha, config, tmp_path):
    store = SavingsStore(tmp_path / "s.db")
    await store.open()

    def factory(script, **settings):
        agent = GeminiAgent(lambda: ToolContext(ha=fake_ha.client, savings=SavingsService(fake_ha.client, config, store)))
        agent.settings = Settings(gemini_api_key="k", model="main-model", fallback_model="lite-model", **settings)
        models = FakeModels(script)
        agent.client = SimpleNamespace(aio=SimpleNamespace(models=models))
        return agent, models

    yield factory
    await store.close()


async def test_parallel_tool_calls_then_answer(make_agent, fake_ha):
    agent, models = make_agent([
        fc_response(
            ("control_devices", {"area": "Гостиная", "domain": "light", "action": "turn_off"}),
            ("control_devices", {"area": "Мастер-спальня", "domain": "climate", "action": "set_temperature", "value": "23"}),
        ),
        text_response("Свет в гостиной выключен, кондиционер в спальне на 23 °C."),
    ])
    answer, ctx = await agent.ask(1, "выключи свет в зале и поставь кондер в спальне на 23")
    assert "23" in answer
    services = {(d, s) for d, s, _ in fake_ha.calls}
    assert services == {("light", "turn_off"), ("climate", "set_temperature")}
    # second request carries both function responses
    _, contents, config = models.requests[1]
    responses = [p.function_response for p in contents[-1].parts]
    assert [r.name for r in responses] == ["control_devices", "control_devices"]
    assert all(r.response["result"]["ok"] for r in responses)
    # system prompt lists the rooms
    assert "Мастер-спальня" in config.system_instruction
    enum = config.tools[0].function_declarations[1].parameters.properties["area"].enum
    assert "Гостиная" in enum and "весь дом" in enum


async def test_savings_report_attaches_photo(make_agent):
    agent, _ = make_agent([fc_response(("get_savings_report", {"period": "week"})), text_response("Отчёт готов")])
    answer, ctx = await agent.ask(1, "сколько сэкономили за неделю")
    assert answer == "Отчёт готов" and len(ctx.pending_photos) == 1


def api_error(code):
    cls = errors.ClientError if code < 500 else errors.ServerError
    return cls(code, {"error": {"code": code, "message": "x", "status": "X"}})


@pytest.mark.parametrize("code", [429, 503])
async def test_overload_switches_to_fallback_without_retrying(make_agent, code):
    agent, models = make_agent([api_error(code), text_response("ok")])
    answer, _ = await agent.ask(1, "привет")
    assert answer == "ok"
    assert [m for m, _, _ in models.requests] == ["main-model", "lite-model"]


async def test_overloaded_model_is_skipped_during_cooldown(make_agent):
    agent, models = make_agent([
        api_error(503),
        fc_response(("get_home_status", {})),  # fallback, tool round 1
        text_response("ok"),  # tool round 2 goes straight to fallback
        text_response("ok2"),  # next message too (another user)
    ])
    await agent.ask(1, "статус")
    await agent.ask(2, "привет")
    assert [m for m, _, _ in models.requests] == ["main-model"] + ["lite-model"] * 3


async def test_cooldown_expires(make_agent, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(gemini_agent.time, "monotonic", lambda: clock[0])
    agent, models = make_agent([api_error(503), text_response("a"), text_response("b")])
    await agent.ask(1, "1")
    clock[0] += gemini_agent.MODEL_COOLDOWN + 1
    await agent.ask(1, "2")
    assert [m for m, _, _ in models.requests] == ["main-model", "lite-model", "main-model"]


async def test_all_models_overloaded_fails_fast(make_agent):
    agent, models = make_agent([api_error(503), api_error(503)])
    with pytest.raises(GeminiUnavailable, match="перегружен"):
        await agent.ask(1, "1")
    with pytest.raises(GeminiUnavailable, match="перегружен"):
        await agent.ask(1, "2")
    assert len(models.requests) == 2  # second message didn't hit the API at all


async def test_transient_500_is_retried_on_same_model(make_agent):
    agent, models = make_agent([api_error(500), text_response("ok")])
    answer, _ = await agent.ask(1, "привет")
    assert answer == "ok"
    assert [m for m, _, _ in models.requests] == ["main-model", "main-model"]


async def test_bad_key_is_explained(make_agent):
    e = errors.ClientError(403, {"error": {"code": 403, "message": "denied", "status": "PERMISSION_DENIED"}})
    agent, _ = make_agent([e])
    with pytest.raises(GeminiUnavailable, match="API-ключ"):
        await agent.ask(1, "привет")


async def test_transcribe_sends_media_without_tools(make_agent):
    agent, models = make_agent([text_response("  «Выключи свет в зале»\n")])
    assert await agent.transcribe(b"OggS....", "audio/ogg") == "Выключи свет в зале"
    model, contents, config = models.requests[0]
    assert model == "main-model" and config.tools is None
    assert contents[0].parts[0].inline_data.mime_type == "audio/ogg"


async def test_transcribe_no_speech(make_agent):
    agent, _ = make_agent([text_response(gemini_agent.NO_SPEECH), text_response("")])
    assert await agent.transcribe(b"x", "video/mp4") == ""
    assert await agent.transcribe(b"x", "video/mp4") == ""


async def test_history_keeps_transcript_for_follow_ups(make_agent):
    agent, models = make_agent([text_response("a1"), text_response("a2")])
    await agent.ask(7, "выключи свет в зале")
    await agent.ask(7, "и в спальне тоже")
    sent = models.requests[1][1]
    assert sent[0].parts[0].text == "выключи свет в зале"
    assert [c.role for c in sent] == ["user", "model", "user"]
    agent.reset(7)
    assert agent.history.get(7) is None


async def test_tool_loop_is_bounded(make_agent):
    agent, _ = make_agent([fc_response(("get_home_status", {}))] * 5)
    answer, _ = await agent.ask(1, "loop")
    assert "шагов" in answer


async def test_no_key():
    agent = GeminiAgent(lambda: None)
    agent.configure(Settings())
    assert agent.client is None


def test_trim_history_starts_at_user_text():
    u = lambda t: types.Content(role="user", parts=[types.Part(text=t)])  # noqa: E731
    m = types.Content(role="model", parts=[types.Part(text="x")])
    fr = types.Content(role="user", parts=[types.Part.from_function_response(name="f", response={})])
    hist = [u("1"), m, fr, m, u("2"), m, u("3"), m]
    trimmed = _trim_history(hist, 2)
    assert trimmed[0].parts[0].text == "2" and len(trimmed) == 4


def test_build_tools_without_areas():
    tool = build_tools([])
    assert tool.function_declarations[0].parameters.properties["area"].enum is None
