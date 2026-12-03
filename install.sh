#!/bin/bash
# Установка:   ./install.sh telegram vk
# Обновление:  git pull && ./install.sh --update telegram vk
set -e
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
usage() { echo "Использование: $0 [--update] telegram и/или vk"; exit 1; }

UPDATE=0; TARGETS=()
for a in "$@"; do
    case "$a" in
        --update) UPDATE=1 ;;
        telegram|vk) TARGETS+=("$a") ;;
        *) usage ;;
    esac
done
[ ${#TARGETS[@]} -gt 0 ] || usage
[ "$(id -u)" = 0 ] || { echo "Запустите от root"; exit 1; }
command -v python3 >/dev/null || { echo "Нужен python3"; exit 1; }
CLAUDE=/root/.local/bin/claude
[ -x "$CLAUDE" ] || { echo "Нет $CLAUDE. Установите: curl -fsSL https://claude.ai/install.sh | bash"; exit 1; }

STATE=/root/.claude-server-setup          # контрольные суммы того, что поставил установщик
STAMP=$(date +%Y%m%d-%H%M%S)
CONFLICTS=()
mkdir -p "$STATE"

sum_of() { sha256sum "$1" | cut -d' ' -f1; }

# Поставить или обновить файл, не теряя ручных правок.
put() {  # источник назначение
    local src=$1 dst=$2 rec new
    rec="$STATE/$(echo "$dst" | tr / _).sha256"
    new=$(sum_of "$src")
    mkdir -p "$(dirname "$dst")"
    if [ ! -e "$dst" ]; then
        cp "$src" "$dst"; echo "$new" > "$rec"
    elif [ "$(sum_of "$dst")" = "$new" ]; then
        echo "$new" > "$rec"
    elif [ "$UPDATE" = 1 ]; then
        if [ -f "$rec" ] && [ "$(sum_of "$dst")" = "$(cat "$rec")" ]; then
            mkdir -p "$STATE/backup/$STAMP$(dirname "$dst")"
            cp -p "$dst" "$STATE/backup/$STAMP$dst"
            cp "$src" "$dst"; echo "$new" > "$rec"; echo "обновлён: $dst"
        else
            cp "$src" "$dst.new"; CONFLICTS+=("$dst")
        fi
    else
        echo "! $dst уже есть, не перезаписываю"
    fi
}

setup_bot() {  # папка, зависимости...
    local name=$1 f; shift
    for f in "$REPO_DIR/$name"/*.py; do put "$f" "/root/$name/$(basename "$f")"; done
    [ -x "/root/$name/venv/bin/pip" ] || python3 -m venv "/root/$name/venv"
    "/root/$name/venv/bin/pip" install -q --upgrade "$@"
    put "$REPO_DIR/$name/$name.service" "/etc/systemd/system/$name.service"
}

UNITS=()
for a in "${TARGETS[@]}"; do
    case "$a" in
        telegram)
            setup_bot tgbot 'python-telegram-bot<23' python-dotenv 'mcp<2' requests
            "$CLAUDE" mcp get telegram >/dev/null 2>&1 ||
                "$CLAUDE" mcp add --scope user telegram -- /root/tgbot/venv/bin/python /root/tgbot/telegram_mcp.py
            UNITS+=(tgbot) ;;
        vk)
            setup_bot vkbot 'vkbottle<5' python-dotenv
            UNITS+=(vkbot) ;;
    esac
done

for zone in codezone analystzone simplezone; do
    put "$REPO_DIR/$zone/CLAUDE.md" "/root/$zone/CLAUDE.md"
done
put "$REPO_DIR/CLAUDE.md" /root/CLAUDE.md
# настройки Claude создаются только один раз и при обновлении не меняются
mkdir -p /root/.claude
[ -e /root/.claude/settings.json ] || cp "$REPO_DIR/claude-settings.json" /root/.claude/settings.json
command -v systemctl >/dev/null && systemctl daemon-reload || true

if [ ${#CONFLICTS[@]} -gt 0 ]; then
    echo; echo "⚠️ Эти файлы изменены вручную (или установлены старой версией), я их не трогал."
    echo "   Новая версия лежит рядом с расширением .new — сравните и перенесите:"
    printf '   diff -u %s{,.new}\n' "${CONFLICTS[@]}"
fi
if [ "$UPDATE" = 1 ]; then
    [ -d "$STATE/backup/$STAMP" ] && echo "Прежние версии: $STATE/backup/$STAMP"
    echo "Перезапустите: systemctl restart ${UNITS[*]}"
else
    echo "Установлено. Дальше: ./set-env.sh telegram|vk, затем systemctl enable --now ${UNITS[*]}"
fi
