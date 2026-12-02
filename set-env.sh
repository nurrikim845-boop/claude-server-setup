#!/bin/bash
# Скрытый ввод токена и ID: ./set-env.sh telegram | vk
set -e
case "$1" in
    telegram) dir=/root/tgbot; var=BOT_TOKEN ;;
    vk)       dir=/root/vkbot; var=VK_TOKEN ;;
    *) echo "Использование: $0 telegram|vk"; exit 1 ;;
esac
[ -d "$dir" ] || { echo "Сначала запустите ./install.sh $1"; exit 1; }
read -rsp "Токен ($var), ввод не отображается: " token; echo
read -rp  "Ваш числовой ID: " uid
[ -n "$token" ] || { echo "Токен пустой"; exit 1; }
[[ "$uid" =~ ^[0-9]+(,[0-9]+)*$ ]] || { echo "ID должен быть числом"; exit 1; }
umask 077
printf '%s=%s\nALLOWED_USER_ID=%s\n' "$var" "$token" "$uid" > "$dir/.env"
chmod 600 "$dir/.env"
echo "Сохранено в $dir/.env"
