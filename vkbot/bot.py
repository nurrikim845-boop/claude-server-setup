#!/usr/bin/env python3
import os
import json
import subprocess
import asyncio
import tempfile
import logging
import shlex
import random
import signal
import threading
from pathlib import Path
from vkbottle.bot import Bot, Message
from vkbottle import Keyboard, KeyboardButtonColor, Text, EMPTY_KEYBOARD
from dotenv import load_dotenv
import aiohttp

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
load_dotenv()


VK_TOKEN = os.getenv("VK_TOKEN")
ALLOWED_USER_IDS = {int(x) for x in os.getenv("ALLOWED_USER_ID", "").split(",") if x.strip()}
CLAUDE_BIN = os.path.expanduser("~/.local/bin/claude")
DATA_FILE = Path("/root/data_vk.json")

bot = Bot(token=VK_TOKEN)


# ── Keyboard ──────────────────────────────────────────────────────────────────

CODEZONE_DIR = "/root/codezone"
ANALYSTZONE_DIR = "/root/analystzone"
SIMPLEZONE_DIR = "/root/simplezone"
# В этих директориях сессия не именуется вручную — всегда продолжается
# самая свежая беседа для директории (через --continue), общая для
# терминала, Telegram и VK: одна и та же ~/.claude/projects/<dir>/*.jsonl.
CONTINUOUS_DIRS = {CODEZONE_DIR, ANALYSTZONE_DIR, SIMPLEZONE_DIR}
# В этих зонах системный промпт не подставляем из state/agent — его держит
# CLAUDE.md самой директории (см. build_cmd).
NO_EXPLICIT_SYSTEM_PROMPT_DIRS = {CODEZONE_DIR, SIMPLEZONE_DIR}
ZONE_TRIGGERS = {"серьёзная задача", "серьезная задача", "рабочая зона", "🔧 рабочая зона"}
SIMPLE_TRIGGERS = {"обычная зона", "простая зона", "🧩 обычная зона"}
STOP_WORDS = {"стоп", "/stop"}

# Рабочая зона: без обычного 10-минутного лимита. Вместо него — большой
# страховочный предохранитель на случай, если claude CLI реально зависнет
# без вывода и без ошибки (иначе процесс мог бы висеть вечно).
ZONE_SAFETY_TIMEOUT = 4 * 60 * 60  # 4 часа
HEARTBEAT_INTERVAL = 120  # сек между "ещё работаю" в зоне

# ── Контроль контекста ──────────────────────────────────────────────────────
# ВАЖНО: usage.cache_read_input_tokens/cache_creation_input_tokens из JSON-
# ответа claude — это СУММА по всем внутренним ходам этого сообщения (см.
# num_turns), а не размер сессии. Если внутри одного ответа было несколько
# вызовов инструментов (Read+Bash+Edit...), каждый повторно "читает" уже
# накопленный контекст — и сумма легко превышает реальный размер сессии в
# несколько раз. Раньше здесь считали именно по usage — отсюда и ложные
# "контекст уже 250к" при коротких переписках. Теперь — по факту: берём
# размер файла сессии на диске (~/.claude/projects/<dir>/<session_id>.jsonl),
# это ровно то, что реально загружается при следующем --continue/--resume.
SOFT_COMPACT_BYTES = 900_000  # мягкий порог: бот предлагает сжать, ждёт слово «сжать»
# Жёсткий порог передаётся в сам claude CLI (--autocompact): если при
# продолжении сессии накопленный контекст уже больше этого — CLI сжимает
# его САМ, ДО обработки хода, ещё до того как мы увидим счёт за токены.
# Именно это остановило бы инцидент с "ребутни сервера" в зоне. Это считает
# сам CLI по своим внутренним данным — той же ошибки суммирования тут нет.
HARD_AUTOCOMPACT = "300k"
COMPACT_YES = {"сжать"}  # только это слово: обычное «да» не должно запускать сжатие


_zone_lock = threading.Lock()
_running_zone_procs: dict[int, subprocess.Popen] = {}
_zone_stop_requested: set[int] = set()


def _kill_proc_group(proc: subprocess.Popen):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def stop_zone_task(peer_id: int) -> bool:
    """Прервать текущую задачу зоны для этого чата. True, если что-то останавливали."""
    with _zone_lock:
        proc = _running_zone_procs.get(peer_id)
        if proc is None or proc.poll() is not None:
            return False
        _zone_stop_requested.add(peer_id)
    _kill_proc_group(proc)
    return True


def main_keyboard() -> Keyboard:
    kb = Keyboard(one_time=False, inline=False)
    kb.add(Text("📊 Статус"),   color=KeyboardButtonColor.SECONDARY)
    kb.add(Text("🔄 Новая сессия"), color=KeyboardButtonColor.PRIMARY)
    kb.row()
    kb.add(Text("💾 Сессии"),   color=KeyboardButtonColor.SECONDARY)
    kb.add(Text("🤖 Агенты"),   color=KeyboardButtonColor.SECONDARY)
    kb.row()
    kb.add(Text("🛠 Инструменты"), color=KeyboardButtonColor.SECONDARY)
    kb.add(Text("📁 Директория"),  color=KeyboardButtonColor.SECONDARY)
    kb.row()
    kb.add(Text("🧠 Модель"),   color=KeyboardButtonColor.SECONDARY)
    kb.add(Text("❓ Помощь"),   color=KeyboardButtonColor.SECONDARY)
    kb.row()
    kb.add(Text("🔧 Рабочая зона"), color=KeyboardButtonColor.POSITIVE)
    kb.add(Text("👔 Аналитик"), color=KeyboardButtonColor.POSITIVE)
    kb.row()
    kb.add(Text("🧩 Обычная зона"), color=KeyboardButtonColor.POSITIVE)
    kb.row()
    return kb


# ── Data ──────────────────────────────────────────────────────────────────────

def default_data() -> dict:
    return {
        "agents": {
            "default": {
                "system_prompt": None,
                "model": "sonnet",
                "work_dir": "/root",
                "allowed_tools": [],
                "disallowed_tools": [],
            }
        },
        "sessions": {},
        "state": {
            "session_id": None,
            "agent": "default",
            "work_dir": "/root",
            "model": None,
            "system_prompt": None,
            "pending_compact": False,
        },
    }


def load_data() -> dict:
    if DATA_FILE.exists():
        return json.loads(DATA_FILE.read_text())
    return default_data()


def save_data(data: dict):
    DATA_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False))


# ── Claude runner ─────────────────────────────────────────────────────────────

def build_cmd(data: dict, message: str) -> list[str]:
    state = data["state"]
    agent = data["agents"].get(state.get("agent", "default"), {})

    cmd = [CLAUDE_BIN, "-p", "--output-format", "json", "--autocompact", HARD_AUTOCOMPACT]

    if state.get("work_dir") in CONTINUOUS_DIRS:
        cmd += ["--continue"]
    elif sid := state.get("session_id"):
        cmd += ["--resume", sid]

    model = state.get("model") or agent.get("model")
    if model:
        cmd += ["--model", model]

    # В рабочих зонах (CODEZONE_DIR, SIMPLEZONE_DIR) системный промпт не
    # подставляем: он должен браться из CLAUDE.md самой директории, а не
    # "тянуться" от ранее активного агента (например, "аналитика") через
    # state/agent.
    is_zone = state.get("work_dir") in NO_EXPLICIT_SYSTEM_PROMPT_DIRS
    system = None if is_zone else (state.get("system_prompt") or agent.get("system_prompt"))
    if system:
        cmd += ["--system-prompt", system]

    if allowed := agent.get("allowed_tools"):
        cmd += ["--allowed-tools"] + allowed

    if disallowed := agent.get("disallowed_tools"):
        cmd += ["--disallowedTools"] + disallowed

    # "--" отделяет опции от текста промпта: если message начинается с "-"
    # (например, пользователь прислал текст с "---" или список с "-"),
    # CLI иначе принимает его за неизвестный флаг и падает с пустым stdout.
    cmd += ["--", message]

    return cmd


def run_claude(message: str, timeout: int = 300, peer_id: int | None = None) -> str:
    data = load_data()
    work_dir = data["state"].get("work_dir") or "/root"
    is_zone = work_dir == CODEZONE_DIR
    timeout = ZONE_SAFETY_TIMEOUT if is_zone else timeout
    cmd = build_cmd(data, message)
    logging.info("CMD (timeout=%ds): %s", timeout, " ".join(cmd))

    def _spawn(cmd):
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=work_dir, env={**os.environ, "HOME": "/root"},
            start_new_session=True,  # своя группа процессов — чтобы можно было убить целиком
        )
        if is_zone and peer_id is not None:
            with _zone_lock:
                _running_zone_procs[peer_id] = proc
        try:
            try:
                out, err = proc.communicate(timeout=timeout)
                timed_out = False
            except subprocess.TimeoutExpired:
                _kill_proc_group(proc)
                out, err = proc.communicate()
                timed_out = True
        finally:
            if is_zone and peer_id is not None:
                with _zone_lock:
                    _running_zone_procs.pop(peer_id, None)
        return out, err, timed_out

    def _check_stopped() -> bool:
        if not (is_zone and peer_id is not None):
            return False
        with _zone_lock:
            stopped = peer_id in _zone_stop_requested
            _zone_stop_requested.discard(peer_id)
        return stopped

    try:
        stdout, stderr, timed_out = _spawn(cmd)
        if _check_stopped():
            return "⏹ Задача остановлена."
        if timed_out:
            return "⏱ Превышен предохранительный лимит выполнения (4 часа) — задача остановлена."

        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            # claude CLI печатает обычный текст (не JSON), если --resume
            # ссылается на несуществующую/устаревшую сессию. Лечим само-
            # исцелением: сбрасываем session_id и пробуем ещё раз с нуля.
            broken_resume = "--resume" in cmd and (
                "No conversation found" in stdout
                or "No conversation found" in stderr
            )
            if broken_resume:
                logging.warning(
                    "Устаревший session_id, начинаю новую сессию: %s",
                    stdout.strip() or stderr.strip(),
                )
                data["state"]["session_id"] = None
                save_data(data)
                cmd = build_cmd(data, message)
                stdout, stderr, timed_out = _spawn(cmd)
                if _check_stopped():
                    return "⏹ Задача остановлена."
                if timed_out:
                    return "⏱ Превышен предохранительный лимит выполнения (4 часа) — задача остановлена."
                parsed = json.loads(stdout)
            else:
                err_detail = (stderr or stdout or "нет вывода")[:300].strip()
                logging.error(
                    "Claude вернул не-JSON: stdout=%r stderr=%r",
                    stdout[:500], stderr[:500],
                )
                raise ValueError(f"Claude не дал ответа. Детали: {err_detail}")
        if new_id := parsed.get("session_id"):
            data["state"]["session_id"] = new_id
            save_data(data)
        if parsed.get("is_error"):
            return f"❌ {parsed.get('result', 'Неизвестная ошибка')}"
        result_text = parsed.get("result", "_(нет вывода)_")
        return result_text + _context_note(data)
    except Exception as e:
        logging.exception("run_claude")
        return f"❌ {e}"


def _claude_session_file(work_dir: str, session_id: str | None) -> Path | None:
    """Файл транскрипта текущей сессии Claude — то, что реально загрузится
    следующим --continue/--resume. None, если сессии ещё нет."""
    if not session_id:
        return None
    f = Path.home() / ".claude" / "projects" / work_dir.replace("/", "-") / f"{session_id}.jsonl"
    return f if f.exists() else None


def _context_note(data: dict) -> str:
    """Мягкий контроль контекста поверх жёсткого --autocompact в build_cmd.

    Жёсткий порог (HARD_AUTOCOMPACT) сжимает историю сам claude CLI, ещё до
    обработки хода — это и есть "обязательное" сжатие. Здесь — более ранний,
    "добровольный" сигнал: если сессия на диске уже заметно выросла, но до
    жёсткого порога не дотягивает, предлагаем сжать и ждём слово
    «сжать», ничего не делая, пока пользователь не согласится явно.

    Меряем размер файла сессии, а НЕ usage.cache_*_tokens из ответа — те
    суммируются по всем внутренним ходам этого сообщения (Read+Bash+Edit...)
    и легко превышают реальный размер сессии в разы (см. комментарий у
    SOFT_COMPACT_BYTES).
    """
    work_dir = data["state"].get("work_dir") or "/root"
    session_id = data["state"].get("session_id")
    f = _claude_session_file(work_dir, session_id)
    size = f.stat().st_size if f else 0
    if size >= SOFT_COMPACT_BYTES:
        data["state"]["pending_compact"] = True
        save_data(data)
        return f"\n\n📦 Сессия на диске уже ~{size // 1000} КБ. Чтобы сжать, напишите «сжать». Остальное выполню как обычно."
    if data["state"].get("pending_compact"):
        data["state"]["pending_compact"] = False
        save_data(data)
    return ""


def run_compact_only(timeout: int = 180) -> str:
    """Сжать текущую сессию (/compact) без выполнения какой-либо задачи."""
    data = load_data()
    work_dir = data["state"].get("work_dir") or "/root"
    cmd = build_cmd(data, "/compact")
    logging.info("CMD compact: %s", " ".join(cmd))
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        cwd=work_dir, env={**os.environ, "HOME": "/root"}, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_proc_group(proc)
        out, err = proc.communicate()
    try:
        parsed = json.loads(out)
    except json.JSONDecodeError:
        logging.error("compact вернул не-JSON: stdout=%r stderr=%r", out[:300], err[:300])
        return "⚠️ Не удалось сжать контекст (пустой/не-JSON ответ)."
    if new_id := parsed.get("session_id"):
        data["state"]["session_id"] = new_id
    data["state"]["pending_compact"] = False
    save_data(data)
    if parsed.get("is_error"):
        return f"⚠️ {parsed.get('result', 'не получилось сжать')}"
    return "✅ " + parsed.get("result", "Контекст сжат.")


# ── Helpers ───────────────────────────────────────────────────────────────────

def split_message(text: str, limit: int = 4096) -> list[str]:
    parts = []
    while len(text) > limit:
        i = text.rfind("\n", 0, limit)
        if i == -1:
            i = limit
        parts.append(text[:i])
        text = text[i:].lstrip("\n")
    parts.append(text)
    return parts


async def send_parts(message: Message, text: str):
    parts = split_message(text)
    for i, part in enumerate(parts):
        kb = main_keyboard() if i == len(parts) - 1 else None
        if kb:
            await message.answer(part, keyboard=kb)
        else:
            await message.answer(part)


async def download_vk_attachments(message: Message) -> str:
    """Скачивает фото/документы из вложений VK-сообщения в /tmp — аналог
    handle_photo/handle_document в TG-боте. Без этого Claude видит
    только текст сообщения, а присланный файл для него как будто не
    существует. Возвращает текстовую приписку с путями (или "", если
    вложений подходящего типа не было)."""
    notes = []
    for att in message.attachments or []:
        try:
            kind = att.type.value
            if kind == "photo" and att.photo and att.photo.sizes:
                best = max(att.photo.sizes, key=lambda s: (s.width or 0) * (s.height or 0))
                fd, tmp_path = tempfile.mkstemp(suffix=".jpg", dir="/tmp")
                os.close(fd)
                async with aiohttp.ClientSession() as session:
                    async with session.get(best.url) as resp:
                        Path(tmp_path).write_bytes(await resp.read())
                notes.append(f"Фото сохранено: {tmp_path}")
            elif kind == "doc" and att.doc and att.doc.url:
                doc = att.doc
                safe_name = Path(doc.title or "file").name
                if doc.ext and not safe_name.lower().endswith(f".{doc.ext.lower()}"):
                    safe_name = f"{safe_name}.{doc.ext}"
                save_path = f"/tmp/{safe_name}"
                async with aiohttp.ClientSession() as session:
                    async with session.get(doc.url) as resp:
                        Path(save_path).write_bytes(await resp.read())
                notes.append(f"Файл сохранён: {save_path}")
        except Exception:
            logging.exception("download_vk_attachments")
            notes.append("⚠️ Не удалось скачать вложение")
    return ("\n\n" + "\n".join(notes)) if notes else ""


async def run_zone_aware(message: Message, task: str) -> str:
    """Выполняет run_claude. Если сейчас активна
    тяжёлая зона — шлёт периодические "ещё работаю" и даёт остановить задачу
    словом "стоп"/"/stop", без обычного таймаута."""
    data = load_data()
    work_dir = data["state"].get("work_dir")
    is_zone = work_dir in (CODEZONE_DIR,)
    loop = asyncio.get_event_loop()

    if not is_zone:
        return await loop.run_in_executor(None, run_claude, task)

    peer_id = message.peer_id

    async def _heartbeat():
        elapsed = 0
        while True:
            await asyncio.sleep(HEARTBEAT_INTERVAL)
            elapsed += HEARTBEAT_INTERVAL
            try:
                await bot.api.messages.send(
                    peer_id=peer_id,
                    message=f"⏳ ещё работаю… ({elapsed // 60} мин)\nОстановить: напиши «стоп»",
                    random_id=random.randint(1, 2**31),
                )
            except Exception:
                logging.exception("heartbeat")

    hb_task = asyncio.create_task(_heartbeat())
    try:
        response = await loop.run_in_executor(None, run_claude, task, 300, peer_id)
    finally:
        hb_task.cancel()
    return response


async def handle_stop(message: Message):
    if stop_zone_task(message.peer_id):
        await message.answer("⏹ Останавливаю текущую задачу…")
    else:
        await message.answer("Сейчас ничего не выполняется.")


def parse_kv(raw_args: list[str]) -> dict:
    result = {}
    for arg in raw_args:
        if "=" not in arg:
            continue
        key, _, val = arg.partition("=")
        key = key.strip().lower()
        val = val.strip()
        if key == "system":
            result["system_prompt"] = val
        elif key == "model":
            result["model"] = val
        elif key in ("dir", "work_dir", "cwd"):
            result["work_dir"] = val
        elif key == "allow":
            result["allowed_tools"] = [t.strip() for t in val.split(",") if t.strip()]
        elif key == "deny":
            result["disallowed_tools"] = [t.strip() for t in val.split(",") if t.strip()]
    return result


def fmt_agent(name: str, agent: dict) -> str:
    lines = [f"** {name} **"]
    lines.append(f"  dir: {agent.get('work_dir', '/root')}")
    if m := agent.get("model"):
        lines.append(f"  model: {m}")
    if s := agent.get("system_prompt"):
        preview = s[:100] + "…" if len(s) > 100 else s
        lines.append(f"  system: {preview}")
    if a := agent.get("allowed_tools"):
        lines.append(f"  allow: {', '.join(a)}")
    if d := agent.get("disallowed_tools"):
        lines.append(f"  deny: {', '.join(d)}")
    return "\n".join(lines)


# ── Command handlers ──────────────────────────────────────────────────────────

async def handle_status(message: Message):
    data = load_data()
    state = data["state"]
    agent_name = state.get("agent", "default")
    agent = data["agents"].get(agent_name, {})

    sid = state.get("session_id")
    sid_str = f"{sid[:8]}…" if sid else "нет"
    model = state.get("model") or agent.get("model") or "по умолчанию"
    work_dir = state.get("work_dir") or agent.get("work_dir") or "/root"
    system = state.get("system_prompt") or agent.get("system_prompt")
    system_str = ((system[:80] + "…") if len(system) > 80 else system) if system else "нет"

    text = (
        f"📊 Статус\n\n"
        f"Агент: {agent_name}\n"
        f"Сессия: {sid_str}\n"
        f"Модель: {model}\n"
        f"Dir: {work_dir}\n"
        f"System: {system_str}"
    )
    await message.answer(text, keyboard=main_keyboard())


async def handle_new(message: Message):
    data = load_data()
    data["state"]["session_id"] = None
    save_data(data)
    await message.answer("🔄 Новая сессия начата.", keyboard=main_keyboard())


async def handle_sessions(message: Message):
    data = load_data()
    sessions = data.get("sessions", {})
    if not sessions:
        await message.answer("Нет сохранённых сессий.", keyboard=main_keyboard())
        return
    current_sid = data["state"].get("session_id")
    lines = ["Сохранённые сессии:"]
    for name, sess in sessions.items():
        active = " ← текущая" if sess.get("session_id") == current_sid else ""
        lines.append(f"• {name} [{sess.get('agent', 'default')}]{active}")
    lines.append("")
    lines.append("Переключиться: /resume <имя>")
    await message.answer("\n".join(lines), keyboard=main_keyboard())


async def handle_help(message: Message):
    text = (
        "Сессии\n"
        "/new — новая сессия\n"
        "/save <name> — сохранить сессию\n"
        "/resume <name> — восстановить\n"
        "/sessions — список сессий\n\n"
        "Агенты\n"
        "/agent list — список\n"
        "/agent create <name> [params]\n"
        "/agent use <name>\n"
        "/agent show [name]\n"
        "/agent edit <name> [params]\n"
        "/agent delete <name>\n\n"
        "Параметры агента:\n"
        'system="..." model=... dir=... allow=T1,T2 deny=T1,T2\n\n'
        "Текущая сессия\n"
        "/model [name] — сменить модель\n"
        "/system [prompt] — системный промпт\n"
        "/cd [path] — рабочая директория\n"
        "/tools show|allow <t>|deny <t>|reset\n"
        "/status — текущий конфиг\n\n"
        "Зоны\n"
        "/zone [задача] — рабочая зона (диспетчер + агенты)\n"
        "/analyst [идея] — зона аналитика (обсудить идею, собрать ТЗ)\n"
        "/simple [задача] — обычная зона (без диспетчера, для мелочи)\n"
        "/stop — остановить текущую задачу в рабочей зоне\n"
        "/exitzone — выйти из зоны\n\n"
        "Контекст\n"
        "Если история сессии разрослась — бот сам предложит: напишите «сжать».\n"
        "Совсем большую историю claude сжимает сам, ещё до ответа.\n"
    )
    await message.answer(text, keyboard=main_keyboard())


async def handle_agent(message: Message, args: list[str]):
    if not args:
        await message.answer(
            "Подкоманды: list create use show edit delete",
            keyboard=main_keyboard(),
        )
        return

    sub = args[0].lower()
    data = load_data()

    if sub == "list":
        agents = data.get("agents", {})
        current = data["state"].get("agent", "default")
        lines = ["Агенты:"]
        for name in agents:
            marker = " ← активный" if name == current else ""
            lines.append(f"• {name}{marker}")
        await message.answer("\n".join(lines), keyboard=main_keyboard())

    elif sub == "create":
        if len(args) < 2:
            await message.answer(
                'Использование: /agent create <name> [system="..." model=... dir=...]',
                keyboard=main_keyboard(),
            )
            return
        name = args[1]
        if name in data["agents"]:
            await message.answer(f"❌ Агент {name} уже существует.", keyboard=main_keyboard())
            return
        try:
            raw_args = shlex.split(message.text)[3:]
        except ValueError:
            raw_args = args[2:]
        config = {
            "system_prompt": None, "model": None, "work_dir": "/root",
            "allowed_tools": [], "disallowed_tools": [],
        }
        config.update(parse_kv(raw_args))
        data["agents"][name] = config
        save_data(data)
        await message.answer(f"✅ Агент создан.\n\n{fmt_agent(name, config)}", keyboard=main_keyboard())

    elif sub == "use":
        if len(args) < 2:
            await message.answer("Использование: /agent use <name>", keyboard=main_keyboard())
            return
        name = args[1]
        if name not in data["agents"]:
            await message.answer(f"❌ Агент {name} не найден.", keyboard=main_keyboard())
            return
        agent = data["agents"][name]
        data["state"].update({
            "agent": name, "session_id": None,
            "work_dir": agent.get("work_dir", "/root"),
            "model": None, "system_prompt": None,
        })
        save_data(data)
        await message.answer(f"✅ Переключён на агент {name}. Новая сессия.", keyboard=main_keyboard())

    elif sub == "show":
        name = args[1] if len(args) > 1 else data["state"].get("agent", "default")
        if name not in data["agents"]:
            await message.answer(f"❌ Агент {name} не найден.", keyboard=main_keyboard())
            return
        await message.answer(fmt_agent(name, data["agents"][name]), keyboard=main_keyboard())

    elif sub == "edit":
        if len(args) < 2:
            await message.answer("Использование: /agent edit <name> [params]", keyboard=main_keyboard())
            return
        name = args[1]
        if name not in data["agents"]:
            await message.answer(f"❌ Агент {name} не найден.", keyboard=main_keyboard())
            return
        try:
            raw_args = shlex.split(message.text)[3:]
        except ValueError:
            raw_args = args[2:]
        updates = parse_kv(raw_args)
        if not updates:
            await message.answer('Укажи параметры: system="..." model=... dir=...', keyboard=main_keyboard())
            return
        data["agents"][name].update(updates)
        save_data(data)
        await message.answer(f"✅ Агент обновлён.\n\n{fmt_agent(name, data['agents'][name])}", keyboard=main_keyboard())

    elif sub == "delete":
        if len(args) < 2:
            await message.answer("Использование: /agent delete <name>", keyboard=main_keyboard())
            return
        name = args[1]
        if name == "default":
            await message.answer("❌ Нельзя удалить агент default.", keyboard=main_keyboard())
            return
        if name not in data["agents"]:
            await message.answer(f"❌ Агент {name} не найден.", keyboard=main_keyboard())
            return
        del data["agents"][name]
        if data["state"].get("agent") == name:
            data["state"]["agent"] = "default"
        save_data(data)
        await message.answer(f"✅ Агент {name} удалён.", keyboard=main_keyboard())

    else:
        await message.answer(f"❌ Неизвестная подкоманда: {sub}", keyboard=main_keyboard())


async def handle_model(message: Message, args: list[str]):
    data = load_data()
    if not args:
        agent = data["agents"].get(data["state"].get("agent", "default"), {})
        current = data["state"].get("model") or agent.get("model") or "по умолчанию"
        await message.answer(
            f"Текущая модель: {current}\nИспользование: /model <name>",
            keyboard=main_keyboard(),
        )
        return
    model = args[0]
    data["state"]["model"] = model
    save_data(data)
    await message.answer(f"✅ Модель сессии: {model}", keyboard=main_keyboard())


async def handle_system(message: Message, args: list[str]):
    data = load_data()
    if not args:
        agent = data["agents"].get(data["state"].get("agent", "default"), {})
        current = data["state"].get("system_prompt") or agent.get("system_prompt") or "нет"
        await message.answer(f"System prompt: {current}", keyboard=main_keyboard())
        return
    prompt = " ".join(args)
    data["state"]["system_prompt"] = prompt
    save_data(data)
    await message.answer("✅ Системный промпт установлен.", keyboard=main_keyboard())


async def handle_cd(message: Message, args: list[str]):
    data = load_data()
    if not args:
        await message.answer(
            f"Текущая директория: {data['state'].get('work_dir', '/root')}\nИспользование: /cd <path>",
            keyboard=main_keyboard(),
        )
        return
    path = args[0]
    if not os.path.isdir(path):
        await message.answer(f"❌ Директория не существует: {path}", keyboard=main_keyboard())
        return
    data["state"]["work_dir"] = path
    save_data(data)
    await message.answer(f"✅ Рабочая директория: {path}", keyboard=main_keyboard())


async def handle_save(message: Message, args: list[str]):
    if not args:
        await message.answer("Использование: /save <name>", keyboard=main_keyboard())
        return
    name = args[0]
    data = load_data()
    sid = data["state"].get("session_id")
    if not sid:
        await message.answer("❌ Нет активной сессии.", keyboard=main_keyboard())
        return
    data["sessions"][name] = {
        "session_id": sid,
        "agent": data["state"].get("agent", "default"),
        "work_dir": data["state"].get("work_dir", "/root"),
    }
    save_data(data)
    await message.answer(f"✅ Сессия сохранена как {name}.", keyboard=main_keyboard())


async def handle_resume(message: Message, args: list[str]):
    if not args:
        await message.answer("Использование: /resume <name>", keyboard=main_keyboard())
        return
    name = args[0]
    data = load_data()
    sess = data["sessions"].get(name)
    if not sess:
        await message.answer(f"❌ Сессия {name} не найдена.", keyboard=main_keyboard())
        return
    data["state"]["session_id"] = sess["session_id"]
    data["state"]["agent"] = sess.get("agent", "default")
    data["state"]["work_dir"] = sess.get("work_dir", "/root")
    data["state"]["model"] = None
    data["state"]["system_prompt"] = None
    save_data(data)
    await message.answer(f"✅ Восстановлена сессия {name}.", keyboard=main_keyboard())


async def handle_zone(message: Message, args: list[str]):
    stop_zone_task(message.peer_id)  # переключение зоны обрывает фоновую задачу прошлой
    data = load_data()
    data["state"]["agent"] = "default"
    data["state"]["work_dir"] = CODEZONE_DIR
    data["state"]["session_id"] = None
    data["state"]["system_prompt"] = None
    save_data(data)

    task = " ".join(args) if args else None
    if task:
        await message.answer("🔧 Рабочая зона активна. Передаю задачу диспетчеру...")
        try:
            response = await run_zone_aware(message, task)
        except Exception as e:
            await message.answer(f"❌ {e}", keyboard=main_keyboard())
            return
        await send_parts(message, response)
    else:
        await message.answer(
            "🔧 Рабочая зона активна\n\n"
            "Я — диспетчер. Опиши задачу — подберу нужных агентов и скиллы.\n\n"
            "Без лимита времени: можно остановить в любой момент словом «стоп» или /stop.\n\n"
            "Выход: /exitzone",
            keyboard=main_keyboard(),
        )


async def handle_analyst(message: Message, args: list[str]):
    stop_zone_task(message.peer_id)  # переключение зоны обрывает фоновую задачу прошлой
    data = load_data()
    # на чистой установке агента ещё нет — создаём; инструкции берутся из CLAUDE.md зоны
    agent = data["agents"].setdefault("analyst", {
        "system_prompt": None, "model": "sonnet", "work_dir": ANALYSTZONE_DIR,
        "allowed_tools": [], "disallowed_tools": [],
    })
    data["state"].update({
        "agent": "analyst",
        "session_id": None,
        "work_dir": agent.get("work_dir", ANALYSTZONE_DIR),
        "model": None,
        "system_prompt": None,
    })
    save_data(data)

    task = " ".join(args) if args else None
    if task:
        await message.answer("👔 Зона аналитика активна. Обдумываю идею...")
        loop = asyncio.get_event_loop()
        try:
            response = await loop.run_in_executor(None, run_claude, task)
        except Exception as e:
            await message.answer(f"❌ {e}", keyboard=main_keyboard())
            return
        await send_parts(message, response)
    else:
        await message.answer(
            "👔 Зона аналитика активна\n\n"
            "Расскажи идею — обсудим не спеша, вопрос за вопросом, и соберём ТЗ.\n\n"
            "Выход: /exitzone",
            keyboard=main_keyboard(),
        )


async def handle_simplezone(message: Message, args: list[str]):
    stop_zone_task(message.peer_id)  # переключение зоны обрывает фоновую задачу прошлой
    data = load_data()
    data["state"]["agent"] = "default"
    data["state"]["work_dir"] = SIMPLEZONE_DIR
    data["state"]["session_id"] = None
    data["state"]["system_prompt"] = None
    save_data(data)

    task = " ".join(args) if args else None
    if task:
        wait_msg = await message.answer("🧩 Обычная зона активна. Делаю...")
        loop = asyncio.get_event_loop()
        try:
            response = await loop.run_in_executor(None, run_claude, task)
        except Exception as e:
            await message.answer(f"❌ {e}", keyboard=main_keyboard())
            return
        await send_parts(message, response)
    else:
        await message.answer(
            "🧩 Обычная зона активна\n\n"
            "Сюда — не проекты, а разовая мелочь: посмотреть лог, дёрнуть команду, "
            "поправить файл, что-то объяснить. Без диспетчера и без команды агентов.\n\n"
            "Для полноценной разработки — 🔧 Рабочая зона.\n"
            "Выход: /exitzone",
            keyboard=main_keyboard(),
        )


async def handle_exitzone(message: Message):
    stop_zone_task(message.peer_id)  # выход из зоны обрывает её фоновую задачу
    data = load_data()
    data["state"]["agent"] = "default"
    data["state"]["work_dir"] = "/root"
    data["state"]["session_id"] = None
    data["state"]["system_prompt"] = None
    save_data(data)
    await message.answer("✅ Обычный режим. Зона отключена.", keyboard=main_keyboard())


async def handle_tools(message: Message, args: list[str]):
    data = load_data()
    agent_name = data["state"].get("agent", "default")
    agent = data["agents"].get(agent_name, {})

    if not args or args[0] == "show":
        allowed = agent.get("allowed_tools", [])
        disallowed = agent.get("disallowed_tools", [])
        text = (
            f"Инструменты агента {agent_name}:\n"
            f"Разрешены: {', '.join(allowed) or 'все'}\n"
            f"Запрещены: {', '.join(disallowed) or 'нет'}"
        )
        await message.answer(text, keyboard=main_keyboard())
        return

    sub = args[0].lower()

    if sub == "allow" and len(args) > 1:
        tool = args[1]
        lst = agent.setdefault("allowed_tools", [])
        if tool not in lst:
            lst.append(tool)
        deny_lst = agent.get("disallowed_tools", [])
        if tool in deny_lst:
            deny_lst.remove(tool)
        data["agents"][agent_name] = agent
        save_data(data)
        await message.answer(f"✅ {tool} добавлен в разрешённые.", keyboard=main_keyboard())

    elif sub == "deny" and len(args) > 1:
        tool = args[1]
        lst = agent.setdefault("disallowed_tools", [])
        if tool not in lst:
            lst.append(tool)
        allow_lst = agent.get("allowed_tools", [])
        if tool in allow_lst:
            allow_lst.remove(tool)
        data["agents"][agent_name] = agent
        save_data(data)
        await message.answer(f"✅ {tool} добавлен в запрещённые.", keyboard=main_keyboard())

    elif sub == "reset":
        agent["allowed_tools"] = []
        agent["disallowed_tools"] = []
        data["agents"][agent_name] = agent
        save_data(data)
        await message.answer("✅ Инструменты сброшены (все разрешены).", keyboard=main_keyboard())

    else:
        await message.answer(
            "Подкоманды: show allow <tool> deny <tool> reset",
            keyboard=main_keyboard(),
        )


# ── Main message handler ──────────────────────────────────────────────────────

BUTTON_HANDLERS = {
    "📊 Статус":        handle_status,
    "🔄 Новая сессия":  handle_new,
    "💾 Сессии":        handle_sessions,
    "🛠 Инструменты":   lambda m: handle_tools(m, []),
    "📁 Директория":    lambda m: handle_cd(m, []),
    "🧠 Модель":        lambda m: handle_model(m, []),
    "❓ Помощь":        handle_help,
    "🔧 Рабочая зона":  lambda m: handle_zone(m, []),
    "👔 Аналитик":      lambda m: handle_analyst(m, []),
    "🧩 Обычная зона":  lambda m: handle_simplezone(m, []),
}


@bot.on.message()
async def handle_message(message: Message):
    if message.from_id not in ALLOWED_USER_IDS:
        logging.info(f"DENIED vk from_id={message.from_id}")
        await message.answer("⛔ Доступ запрещён")
        return

    text = (message.text or "").strip()
    file_note = await download_vk_attachments(message)

    # Если только что предлагали сжать контекст — проверяем слово «сжать» ДО
    # всего остального и НЕ выполняем это сообщение как задачу.
    data = load_data()
    if data["state"].get("pending_compact"):
        if text.lower().strip() in COMPACT_YES:
            wait_msg = await message.answer("📦 Сжимаю контекст...")
            loop = asyncio.get_event_loop()
            note = await loop.run_in_executor(None, run_compact_only)
            await message.answer(note, keyboard=main_keyboard())
            return
        data["state"]["pending_compact"] = False
        save_data(data)
        # другое сообщение — тихо снимаем вопрос и обрабатываем сообщение как обычно

    # Кнопки клавиатуры
    if text in BUTTON_HANDLERS:
        await BUTTON_HANDLERS[text](message)
        return

    # Триггер рабочей зоны по ключевым словам
    if text.lower().strip() in ZONE_TRIGGERS:
        await handle_zone(message, [])
        return

    # Триггер обычной зоны по ключевым словам
    if text.lower().strip() in SIMPLE_TRIGGERS:
        await handle_simplezone(message, [])
        return

    # Остановить текущую задачу зоны
    if text.lower().strip() in STOP_WORDS:
        await handle_stop(message)
        return

    # Агенты: /agent list|create|use|show|edit|delete
    if text.lower() == "🤖 агенты" or text.lower() == "агенты":
        await handle_agent(message, ["list"])
        return

    # Команды /cmd — если команда не распознана (например, прислали лог/путь
    # вроде "/var/log/..." или код, начинающийся с "/"), не ругаемся, а
    # проваливаемся ниже и отправляем это как обычное сообщение боту.
    if text.startswith("/"):
        parts = text[1:].split()
        cmd = parts[0].lower() if parts else ""
        args = parts[1:]
        known = True

        if cmd == "start":
            await message.answer(
                "👋 Claude Code Bot\n\nПиши команды или вопросы. /help — список команд.",
                keyboard=main_keyboard(),
            )
        elif cmd == "help":
            await handle_help(message)
        elif cmd == "status":
            await handle_status(message)
        elif cmd == "new":
            await handle_new(message)
        elif cmd == "save":
            await handle_save(message, args)
        elif cmd == "resume":
            await handle_resume(message, args)
        elif cmd == "sessions":
            await handle_sessions(message)
        elif cmd == "agent":
            await handle_agent(message, args)
        elif cmd == "model":
            await handle_model(message, args)
        elif cmd == "system":
            await handle_system(message, args)
        elif cmd == "cd":
            await handle_cd(message, args)
        elif cmd == "tools":
            await handle_tools(message, args)
        elif cmd == "zone":
            await handle_zone(message, args)
        elif cmd == "analyst":
            await handle_analyst(message, args)
        elif cmd == "simple":
            await handle_simplezone(message, args)
        elif cmd == "exitzone":
            await handle_exitzone(message)
        elif cmd == "stop":
            await handle_stop(message)
        elif cmd == "menu":
            await message.answer("Клавиатура активна.", keyboard=main_keyboard())
        else:
            known = False

        if known:
            return
        # неизвестная "команда" — не возвращаемся, идём дальше как обычное сообщение

    # Обычное сообщение → Claude
    task_text = (text + file_note) if file_note else text
    data = load_data()
    if data["state"].get("work_dir") in (CODEZONE_DIR,):
        try:
            response = await run_zone_aware(message, task_text)
        except Exception as e:
            logging.exception("handle_message zone")
            await message.answer(f"❌ {e}")
            return
        await send_parts(message, response)
        return

    wait_msg = await message.answer("📎 Получаю файл..." if file_note else "⏳ Выполняю...")
    loop = asyncio.get_event_loop()
    try:
        response = await loop.run_in_executor(None, run_claude, task_text)
    except Exception as e:
        logging.exception("handle_message")
        await bot.api.messages.edit(
            peer_id=message.peer_id,
            message_id=wait_msg.message_id,
            message=f"❌ {e}",
        )
        return

    # Удалить "⏳" и отправить ответ
    try:
        cmid = wait_msg.conversation_message_id
        if cmid:
            await bot.api.messages.delete(
                peer_id=message.peer_id,
                cmids=[cmid],
                delete_for_all=1,
            )
    except Exception:
        pass
    await send_parts(message, response)


# ── Entry ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if not VK_TOKEN:
        print("❌ Укажи VK_TOKEN в .env файле")
        exit(1)
    if not ALLOWED_USER_IDS:
        print("❌ Укажи ALLOWED_USER_ID в .env файле")
        exit(1)
    logging.info("VK бот запущен")
    bot.run_forever()
