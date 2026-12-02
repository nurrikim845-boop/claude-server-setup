# Claude Code на сервере

Claude Code на Linux-сервере с доступом из Telegram и VK.

## Возможности
- Telegram- и VK-боты как интерфейс к Claude Code
- Сессии: `/new`, `/save`, `/resume`, `/sessions`, `/status`
- Настройки: `/agent`, `/model`, `/system`, `/cd`, `/tools`
- 🔧 Рабочая зона (`/zone`) — диспетчер с каталогом агентов
- 👔 Аналитик (`/analyst`) — из идеи в техническое задание
- 🧩 Обычная зона (`/simple`) — разовые задачи
- MCP Telegram: отправка сообщений, фото и файлов

## Структура
```
tgbot/        Telegram-бот и telegram_mcp.py
vkbot/        VK-бот и send_file.py
codezone/     инструкции рабочей зоны
analystzone/  инструкции аналитика
simplezone/   инструкции обычной зоны
CLAUDE.md     общие правила агента
claude-settings.json
install.sh
```

## Установка
Нужны Ubuntu 22.04+, Python 3.11+, Claude Code CLI.

```bash
git clone https://github.com/nurrikim845-boop/claude-server-setup.git
cd claude-server-setup
sudo ./install.sh
```
Затем заполнить `.env` ботов и выполнить `systemctl enable --now tgbot vkbot`.

> Боты запускают Claude с широкими правами. Указывайте в `ALLOWED_USER_ID` только себя.

## Основано на
- [Claude Code Handbook на русском](https://github.com/sfrangulov/claude-code-handbook-ru)

## Лицензия
MIT
