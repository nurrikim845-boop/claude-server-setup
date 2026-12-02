# Claude Code на своём сервере: Telegram и VK

Пишете боту в Telegram или VK — Claude Code выполняет задачу на вашем сервере и отвечает вам.

## Быстрый старт

1. Подготовьте всё по [PREPARE.md](PREPARE.md): сервер, аккаунт Claude, бот.
2. Зайдите на сервер, установите Claude Code и запустите его:
   ```bash
   curl -fsSL https://claude.ai/install.sh | bash
   ~/.local/bin/claude
   ```
3. Вставьте в Claude:
   ```
   Разверни у меня проект https://github.com/nurrikim845-boop/claude-server-setup
   Прочитай SETUP.md и веди меня по шагам.
   ```
4. Отвечайте на вопросы.

Используете другую нейросеть (Codex, Gemini и т.п.)? Дайте ей [ADAPT.md](ADAPT.md).

## Возможности
- Telegram- и VK-боты как интерфейс к Claude Code
- Сессии: `/new`, `/save`, `/resume`, `/sessions`, `/status`
- Настройки: `/agent`, `/model`, `/system`, `/cd`, `/tools`
- 🔧 Рабочая зона (`/zone`): диспетчер с каталогом агентов
- 👔 Аналитик (`/analyst`): из идеи в техническое задание
- 🧩 Обычная зона (`/simple`): разовые задачи
- Отправка файлов в Telegram и VK

## ⚠️ Безопасность
Боты работают от root, а Claude может выполнять любые команды без подтверждения.
Кто получил доступ к вашему боту или аккаунту мессенджера, тот управляет сервером.
Берите отдельный сервер без важных данных и указывайте в `ALLOWED_USER_ID` только себя.

## Структура
```
PREPARE.md    что подготовить человеку
SETUP.md      инструкция по установке для нейросети
ADAPT.md      переделка под другую нейросеть
install.sh    установщик
set-env.sh    скрытый ввод токенов
tgbot/  vkbot/                      боты
codezone/ analystzone/ simplezone/  инструкции зон
CLAUDE.md     общие правила агента
```

## Основано на
- [Claude Code Handbook на русском](https://github.com/sfrangulov/claude-code-handbook-ru)

## Лицензия
MIT
