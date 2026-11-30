# Changelog

## 0.1.1

- Сборка без устаревшего `build.yaml`: базовый образ задан прямо в `Dockerfile`.
- Исправлен запуск в Home Assistant.

## 0.1.0

- Первый выпуск.
- Ingress-панель: ключи API, выбор модели, прокси, whitelist, тариф и мощности, самодиагностика, карта комнат, живой журнал.
- Telegram-бот (aiogram 3, Long Polling): текст и голосовые, команды `/status`, `/report`, `/reset`.
- Gemini Function Calling: `get_home_status`, `control_devices`, `get_savings_report`, параллельные вызовы, ретраи и резервная модель.
- Учёт экономии по датчикам присутствия (SQLite) или по сенсорам `sensor.*energy_saved*` из HA.
- PNG-дашборд экономии: сумма, кВт·ч, разбивка по комнатам и дням.
