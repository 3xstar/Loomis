# Релей Loomis

Установите зависимости из корневого `requirements.txt`. На сервере задайте в корневом `.env`:

```dotenv
BOT_TOKEN=
BREVO_API_KEY=
SMTP_PASSWORD=
RELAY_SECRET=
```

Для почты достаточно одного рабочего провайдера. Если адрес Gmail отличается от адреса отправителя по умолчанию, задайте `SMTP_USER` и `SMTP_FROM`. Сгенерируйте случайный секрет командой `python -c "import secrets; print(secrets.token_urlsafe(32))"`.

Запустите `start_relay.bat` или `uvicorn relay_server.main:app --host 0.0.0.0 --port 8787`. Запускайте один процесс релея на токен Telegram. Для доступа из интернета разместите релей за HTTPS-прокси.

В `.env` рядом с Loomis.exe или в окружении клиента задайте:

```dotenv
LOOMIS_RELAY_URL=https://relay.example.com
RELAY_SECRET=
```

Используйте тот же секрет на сервере и на доверенных клиентах. Клиент использует релей для Telegram при пустом `BOT_TOKEN` и для почты при пустом `BREVO_API_KEY`. Telegram-подтверждения и интервал почтовой отправки в релей-сервере хранятся в памяти процесса. После перезапуска запросите новое подтверждение.
