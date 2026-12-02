#!/usr/bin/env python3
"""Telegram MCP Server — send messages, photos, documents to the owner."""
import os
import sys
sys.path.insert(0, os.path.dirname(__file__))

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

import requests
from mcp.server.fastmcp import FastMCP

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CHAT_ID = os.getenv("ALLOWED_USER_ID", "").split(",")[0].strip()
API = f"https://api.telegram.org/bot{BOT_TOKEN}"

mcp = FastMCP("telegram")


def _post(method: str, **kwargs) -> dict:
    r = requests.post(f"{API}/{method}", timeout=30, **kwargs)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram error: {data.get('description', data)}")
    return data


@mcp.tool()
def send_message(text: str) -> str:
    """Send a text message to the owner in Telegram."""
    _post("sendMessage", json={"chat_id": CHAT_ID, "text": text})
    return f"✅ Message sent."


@mcp.tool()
def send_photo(file_path: str, caption: str = "") -> str:
    """Send a photo (PNG/JPG) to the owner in Telegram. file_path — absolute path on server."""
    with open(file_path, "rb") as f:
        _post("sendPhoto", data={"chat_id": CHAT_ID, "caption": caption}, files={"photo": f})
    return f"✅ Photo sent: {file_path}"


@mcp.tool()
def send_document(file_path: str, caption: str = "") -> str:
    """Send any file to the owner in Telegram. file_path — absolute path on server."""
    with open(file_path, "rb") as f:
        _post("sendDocument", data={"chat_id": CHAT_ID, "caption": caption}, files={"document": f})
    return f"✅ Document sent: {file_path}"


if __name__ == "__main__":
    mcp.run(transport="stdio")
