# HA AI Telegram Assistant

Аддон для **Home Assistant OS / Supervised**: Telegram-бот + Google Gemini (Function Calling) +
встроенная панель настроек (Ingress) + PNG-отчёты об экономии электроэнергии от датчиков присутствия.

- Long Polling — не нужны белый IP, домен и SSL.
- Структура дома (зоны и устройства) считывается из HA автоматически — код не правится под клиента.
- ИИ только выбирает инструмент; данные, управление и расчёты — детерминированный Python.

## Установка

1. В Home Assistant: **Настройки → Дополнения → Магазин дополнений → ⋮ → Репозитории**.
2. Добавьте URL: `https://github.com/bekworkbook-cloud/tg_assistant`
3. Установите **AI Telegram Assistant**, запустите и откройте **AI Assistant** в боковом меню.

Подробная инструкция по настройке и стандарту монтажа — в [ai_telegram_assistant/DOCS.md](ai_telegram_assistant/DOCS.md).

## Структура

```text
repository.yaml                 # метаданные репозитория для магазина дополнений
ai_telegram_assistant/
├── config.yaml                 # манифест: Ingress (8099), homeassistant_api
├── build.yaml / Dockerfile     # python:3.11-alpine, amd64 + aarch64
├── run.sh / requirements.txt
└── app/
    ├── main.py                 # единый asyncio-цикл: uvicorn + aiogram + трекер экономии
    ├── config_manager.py       # /data/settings.json, hot-reload
    ├── ha_client.py            # REST/WebSocket HA, зоны через /api/template, поиск комнат
    ├── gemini_agent.py         # google-genai, ручной цикл function calling, ретраи
    ├── tools.py                # get_home_status / control_devices / get_savings_report
    ├── savings_tracker.py      # учёт экономии (SQLite) и отчёты
    ├── dashboard_gen.py        # PNG-дашборд (matplotlib, BytesIO)
    ├── bot.py                  # aiogram 3: whitelist, команды, голос
    ├── web.py                  # FastAPI API для Ingress UI
    └── web/index.html          # одностраничный UI (только относительные пути)
tests/                          # pytest: фейковый HA, мок Gemini
```

## Разработка

```bash
pip install -r requirements-dev.txt
```

```bash
pytest -q
```

Локальный запуск против реального HA (long-lived token из профиля пользователя):

```bash
cd ai_telegram_assistant && HA_URL=http://homeassistant.local:8123 HA_TOKEN=... DATA_DIR=./.data ALLOW_ALL_IPS=1 python -m app.main
```

Панель откроется на `http://localhost:8099/`.

## Релиз

Поднимите `version` в `ai_telegram_assistant/config.yaml`, допишите `CHANGELOG.md`, создайте тег —
Home Assistant предложит обновление в один клик.
