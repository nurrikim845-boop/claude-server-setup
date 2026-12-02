#!/bin/bash
# Установка (от root): ./install.sh telegram vk
set -e
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ "$(id -u)" = 0 ] || { echo "Запустите от root"; exit 1; }
[ $# -gt 0 ] || { echo "Использование: $0 telegram и/или vk"; exit 1; }
for a in "$@"; do [[ "$a" == telegram || "$a" == vk ]] || { echo "Неизвестно: $a"; exit 1; }; done
command -v python3 >/dev/null || { echo "Нужен python3"; exit 1; }
CLAUDE=/root/.local/bin/claude
[ -x "$CLAUDE" ] || { echo "Нет $CLAUDE. Установите: curl -fsSL https://claude.ai/install.sh | bash"; exit 1; }

setup_bot() {  # папка, зависимости...
    local name=$1; shift
    if [ -e "/root/$name/bot.py" ]; then
        echo "! /root/$name уже установлен, файлы не перезаписываю"
    else
        mkdir -p "/root/$name"
        cp "$REPO_DIR/$name"/*.py "/root/$name/"
    fi
    [ -x "/root/$name/venv/bin/pip" ] || python3 -m venv "/root/$name/venv"
    "/root/$name/venv/bin/pip" install -q "$@"
    [ -e "/etc/systemd/system/$name.service" ] || cp "$REPO_DIR/$name/$name.service" /etc/systemd/system/
}

for a in "$@"; do
    case "$a" in
        telegram)
            setup_bot tgbot 'python-telegram-bot<23' python-dotenv 'mcp<2' requests
            "$CLAUDE" mcp get telegram >/dev/null 2>&1 ||
                "$CLAUDE" mcp add --scope user telegram -- /root/tgbot/venv/bin/python /root/tgbot/telegram_mcp.py ;;
        vk)
            setup_bot vkbot 'vkbottle<5' python-dotenv ;;
    esac
done

for zone in codezone analystzone simplezone; do
    mkdir -p "/root/$zone"
    [ -e "/root/$zone/CLAUDE.md" ] || cp "$REPO_DIR/$zone/CLAUDE.md" "/root/$zone/"
done
[ -e /root/CLAUDE.md ] || cp "$REPO_DIR/CLAUDE.md" /root/CLAUDE.md
mkdir -p /root/.claude
[ -e /root/.claude/settings.json ] || cp "$REPO_DIR/claude-settings.json" /root/.claude/settings.json
command -v systemctl >/dev/null && systemctl daemon-reload || true

echo "Установлено. Дальше: ./set-env.sh telegram|vk, затем systemctl enable --now tgbot|vkbot"
