#!/bin/bash
# Claude Server Setup — быстрая установка (запускать от root)
set -e
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
command -v python3 >/dev/null || { echo "Нужен python3"; exit 1; }
command -v claude  >/dev/null || echo "! Установи Claude Code CLI: npm install -g @anthropic-ai/claude-code"

setup_bot() {  # имя, зависимости...
    local name=$1; shift
    mkdir -p "/root/$name"
    cp "$REPO_DIR/$name"/*.py "$REPO_DIR/$name/$name.service" "/root/$name/"
    [ -d "/root/$name/venv" ] || python3 -m venv "/root/$name/venv"
    "/root/$name/venv/bin/pip" install -q "$@"
    [ -f "/root/$name/.env" ] || cp "$REPO_DIR/$name/.env.example" "/root/$name/.env"
    cp "/root/$name/$name.service" /etc/systemd/system/
}
setup_bot tgbot python-telegram-bot python-dotenv mcp requests
setup_bot vkbot vkbottle python-dotenv requests

for zone in codezone analystzone simplezone; do
    mkdir -p "/root/$zone"
    [ -f "/root/$zone/CLAUDE.md" ] || cp "$REPO_DIR/$zone/CLAUDE.md" "/root/$zone/"
done
[ -f /root/CLAUDE.md ] || cp "$REPO_DIR/CLAUDE.md" /root/CLAUDE.md
mkdir -p /root/.claude
[ -f /root/.claude/settings.json ] || cp "$REPO_DIR/claude-settings.json" /root/.claude/settings.json
systemctl daemon-reload

echo "Готово. Заполни /root/tgbot/.env и /root/vkbot/.env, затем:"
echo "  systemctl enable --now tgbot vkbot"
