# Claude Code на своём сервере: Telegram и VK

Пишете боту в Telegram или VK — Claude Code выполняет задачу на вашем сервере и отвечает вам.

## Что это

Готовая основа, которая превращает обычный сервер в личного AI-помощника с управлением из мессенджера.

```mermaid
flowchart LR
    U([Вы]) --> M[Telegram / VK]
    M --> B[Бот на вашем сервере]
    B --> C[Claude Code]
    C --> N[🏠 Обычный режим<br>/root]
    C --> S[🧩 Обычная зона<br>разовые задачи]
    C --> A[👔 Аналитик<br>идея → ТЗ]
    C --> W[🔧 Рабочая зона<br>диспетчер]
    W --> T[Команда агентов]
    C -. файлы и ответы .-> M
```

### Как работает рабочая зона

```mermaid
sequenceDiagram
    actor U as Вы
    participant D as Архитектор
    participant Mg as Менеджер
    participant T as Агенты
    U->>D: Задача
    D->>U: План
    D->>Mg: Подбери команду
    Mg->>D: 2–6 агентов
    D->>U: Подтвердите состав
    U->>D: Да
    D->>T: Подзадачи
    T->>D: Результаты
    D->>U: Итог
```

### Пример

```
Вы:     /zone добавь вход через Google в мой сайт на FastAPI
Claude: 📐 План: ...
        📦 Команда: backend, security-auditor, api-designer
        Подходит?
Вы:     да
```

## Возможности

| | Что умеет |
|---|---|
| 💬 Чат | задачи для Claude прямо из Telegram или VK |
| 💾 Сессии | `/new`, `/save`, `/resume`, `/sessions`, `/status` |
| ⚙️ Настройки | `/agent`, `/model`, `/system`, `/cd`, `/tools` |
| 🔧 Рабочая зона | `/zone`: план, команда агентов, `/stop` для остановки |
| 👔 Аналитик | `/analyst`: обсуждает идею и собирает техническое задание |
| 🧩 Обычная зона | `/simple`: разовые задачи без диспетчера |
| 📎 Файлы | присылает вам файлы и фото в Telegram и VK |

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
