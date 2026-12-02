# Инструкция по установке (для нейросети)

Ты помогаешь человеку развернуть этот проект на его сервере. Он может быть новичком.

## Правила
- Говори по-русски, просто. Один шаг за раз, после каждого проверяй результат.
- Никогда не проси присылать токены и пароли в чат. Их вводят только через `./set-env.sh`
  в отдельном терминале. Не выводи содержимое `.env`.
- Не перезаписывай существующие файлы и не удаляй чужое без явного согласия.
- Не говори «готово», пока человек не получил ответ от бота.

## Шаги
1. **Предупреди о риске и получи согласие**: боты работают от root, Claude выполняет команды
   без подтверждения; доступ к боту = доступ к серверу. Спроси, отдельный ли это сервер.
2. **Проверь сервер**: `cat /etc/os-release; whoami; free -h; df -h /; python3 --version`.
   Нужны root, Ubuntu 22.04+, от 2 ГБ памяти.
   Если есть `/root/CLAUDE.md`, `/root/tgbot`, `/root/vkbot` или `/root/.claude/settings.json`,
   покажи это и спроси, что делать.
3. **Пакеты**: `apt update && apt install -y git python3-venv curl`.
4. **Claude Code** должен быть в `/root/.local/bin/claude` (боты ищут его там).
   Если нет: `curl -fsSL https://claude.ai/install.sh | bash`, затем человек входит в аккаунт.
5. **Код**: `git clone https://github.com/nurrikim845-boop/claude-server-setup /root/claude-server-setup`.
6. **Спроси, что ставить**: Telegram, VK или оба. Проверь по [PREPARE.md](PREPARE.md), что бот
   или сообщество созданы. Если нет, проведи по пунктам.
7. **Установка**: `cd /root/claude-server-setup && ./install.sh telegram vk` (оставь нужное).
8. **Токены**: попроси человека самому выполнить в отдельном SSH-окне
   `cd /root/claude-server-setup && ./set-env.sh telegram` и/или `./set-env.sh vk`.
9. **Запуск**: `systemctl enable --now tgbot` и/или `systemctl enable --now vkbot`,
   затем `systemctl status ... --no-pager` и `journalctl -u ... -n 30 --no-pager`.
10. **Проверка**: человек пишет боту «привет» и получает ответ. Потом проверь кнопку
    «Обычная зона» и просьбу прислать текстовый файл.
11. **Расскажи** коротко про `/new`, `/zone`, `/analyst`, `/simple`, `/stop`.

## Частые проблемы
| Симптом | Что проверить |
|---|---|
| Бот молчит | `journalctl -u tgbot -n 50 --no-pager` (или `vkbot`) |
| «Доступ запрещён» | ID в `.env`; отказанный ID виден в логе (строка `DENIED`) |
| Ошибка Claude | запустить `/root/.local/bin/claude` вручную: выполнен ли вход |
| VK молчит, в логе тихо | Long Poll API и событие «Входящее сообщение» |
| `Conflict` в Telegram | тот же токен запущен где-то ещё |

## Голосовые сообщения (по желанию, только Telegram)
`apt install -y ffmpeg && /root/tgbot/venv/bin/pip install openai-whisper`
Занимает несколько гигабайт диска и требует памяти. Спроси, нужно ли.

## Удаление
Только по просьбе человека:
`systemctl disable --now tgbot vkbot`, удалить `/etc/systemd/system/{tgbot,vkbot}.service`,
`systemctl daemon-reload`. Папки в `/root` удалять после отдельного подтверждения.
