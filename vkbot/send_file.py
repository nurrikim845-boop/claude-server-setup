#!/usr/bin/env python3
"""Отправить файл пользователю в VK (документом) от имени VK-бота.

    python3 /root/vkbot/send_file.py <файл> [подпись] [--to USER_ID]

Без --to шлёт первому ID из ALLOWED_USER_ID в /root/vkbot/.env. Токен — VK_TOKEN оттуда же.
Только стандартная библиотека. Лимит VK на документ — 200 МБ.
"""
import argparse
import json
import mimetypes
import random
import sys
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ENV = Path("/root/vkbot/.env")
V = "5.199"


def env():
    out = {}
    for line in ENV.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("'\"")
    return out


def api(method, token, **params):
    data = urllib.parse.urlencode({**params, "access_token": token, "v": V}).encode()
    with urllib.request.urlopen(f"https://api.vk.com/method/{method}", data, timeout=60) as r:
        res = json.load(r)
    if "error" in res:
        sys.exit(f"VK {method}: {res['error'].get('error_msg')}")
    return res["response"]


def upload(url, path: Path):
    b = uuid.uuid4().hex
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    name = path.name.replace('"', "")  # имя в UTF-8 как есть: filename*= VK не принимает (ERR_UPLOAD_BAD_SIGNATURE)
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
            f"Content-Type: {ctype}\r\n\r\n").encode() \
        + path.read_bytes() + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(url, body, {"Content-Type": f"multipart/form-data; boundary={b}"})
    with urllib.request.urlopen(req, timeout=15) as r:  # таймаут на операцию сокета, не на всю загрузку
        res = json.load(r)
    if "file" not in res:
        sys.exit(f"VK upload: {res}")
    return res["file"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("caption", nargs="?", default="")
    ap.add_argument("--to", type=int)
    a = ap.parse_args()
    path = Path(a.file)
    if not path.is_file():
        sys.exit(f"нет файла: {path}")
    e = env()
    token = e["VK_TOKEN"]
    peer = a.to or int(e["ALLOWED_USER_ID"].split(",")[0])

    # часть серверов загрузки VK (pu.vk.com) периодически не отвечает отсюда — берём другой и пробуем снова
    for attempt in range(6):
        srv = api("docs.getMessagesUploadServer", token, type="doc", peer_id=peer)
        try:
            file = upload(srv["upload_url"], path)
            break
        except OSError as e:
            print(f"сервер загрузки не ответил ({e}), пробую другой", file=sys.stderr)
    else:
        sys.exit("VK upload: ни один сервер загрузки не ответил")
    saved = api("docs.save", token, file=file, title=path.name)
    doc = saved["doc"] if isinstance(saved, dict) else saved[0]
    api("messages.send", token, peer_id=peer, random_id=random.randint(1, 2**31),
        message=a.caption, attachment=f"doc{doc['owner_id']}_{doc['id']}")
    print(f"OK отправлено в VK {peer}: {path.name}")


if __name__ == "__main__":
    main()
