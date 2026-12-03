#!/usr/bin/env python3
import os
import json
import subprocess
import asyncio
import tempfile
import logging
import shlex
import signal
import threading
from pathlib import Path
from telegram import Update, ReplyKeyboardMarkup, KeyboardButton, BotCommand, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from telegram.ext import ApplicationBuilder, MessageHandler, CommandHandler, CallbackQueryHandler, ContextTypes, filters
from dotenv import load_dotenv

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
# httpx на уровне INFO пишет в журнал URL запроса вместе с токеном бота
logging.getLogger("httpx").setLevel(logging.WARNING)
load_dotenv()


BOT_TOKEN = os.getenv("BOT_TOKEN")
ALLOWED_USER_IDS = {int(x) for x in os.getenv("ALLOWED_USER_ID", "").split(",") if x.strip()}
CLAUDE_BIN = os.path.expanduser("~/.local/bin/claude")
DATA_FILE = Path("/root/data.json")
LEGACY_SESSION_FILE = Path("/root/tgbot/.session_id")


# ── Keyboard ──────────────────────────────────────────────────────────────────

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        [KeyboardButton("🔧 Рабочая зона"), KeyboardButton("👔 Аналитик"), KeyboardButton("🧩 Обычная зона")],
        [KeyboardButton("📊 Статус"),      KeyboardButton("🔄 Новая"),      KeyboardButton("💾 Сессии")],
        [KeyboardButton("🤖 Агенты")],
        [KeyboardButton("🧠 Модель"),      KeyboardButton("🛠 Инструменты"),KeyboardButton("📁 Директория")],
        [KeyboardButton("📝 Промпт"),      KeyboardButton("🚪 Выйти"),      KeyboardButton("❓ Помощь")],
    ],
    resize_keyboard=True,
)

COMMANDS_KEYBOARD = InlineKeyboardMarkup([
    [InlineKeyboardButton("📊 Статус",          callback_data="status"),
     InlineKeyboardButton("🔄 Новая сессия",    callback_data="new")],
    [InlineKeyboardButton("💾 Сессии",          callback_data="sessions"),
     InlineKeyboardButton("🤖 Агенты",          callback_data="agent")],
    [InlineKeyboardButton("🛠 Инструменты",     callback_data="tools"),
     InlineKeyboardButton("📁 Директория",      callback_data="cd")],
    [InlineKeyboardButton("🧠 Модель",          callback_data="model"),
     InlineKeyboardButton("🔧 Рабочая зона",    callback_data="zone")],
    [InlineKeyboardButton("👔 Аналитик",        callback_data="analyst"),
     InlineKeyboardButton("🧩 Обычная зона",    callback_data="simple")],
])


class FakeUpdate:
    """Позволяет вызывать message-хэндлеры из callback_query без рефакторинга."""
    def __init__(self, query):
        self.message = query.message
        self.effective_user = query.from_user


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

# Рабочая зона: без обычного 10-минутного лимита и без страховочного
# предохранителя — None означает communicate() без timeout, ждём сколько нужно.
ZONE_SAFETY_TIMEOUT = None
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


STOP_KEYBOARD = InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Стоп", callback_data="zone_stop")]])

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


def stop_zone_task(chat_id: int) -> bool:
    """Прервать текущую задачу зоны для этого чата. True, если что-то останавливали."""
    with _zone_lock:
        proc = _running_zone_procs.get(chat_id)
        if proc is None or proc.poll() is not None:
            return False
        _zone_stop_requested.add(chat_id)
    _kill_proc_group(proc)
    return True

BOT_COMMANDS = [
    BotCommand("help",     "❓ Список всех команд"),
    BotCommand("status",   "📊 Текущий конфиг (агент, модель, dir)"),
    BotCommand("new",      "🔄 Новая сессия (агент сохраняется)"),
    BotCommand("save",     "💾 Сохранить сессию: /save <name>"),
    BotCommand("resume",   "▶️ Восстановить сессию: /resume <name>"),
    BotCommand("sessions", "🗂 Список сохранённых сессий"),
    BotCommand("agent",    "🤖 Агенты: list / create / use / show / edit / delete"),
    BotCommand("model",    "🧠 Сменить модель: /model <name>"),
    BotCommand("system",   "📝 Системный промпт сессии"),
    BotCommand("cd",       "📁 Рабочая директория: /cd <path>"),
    BotCommand("tools",    "🛠 Инструменты: show / allow / deny / reset"),
    BotCommand("menu",     "⌨️ Показать клавиатуру быстрых действий"),
    BotCommand("zone",     "🔧 Рабочая зона с агентами: /zone [задача]"),
    BotCommand("analyst",  "👔 Зона аналитика: обсудить идею и собрать ТЗ"),
    BotCommand("simple",   "🧩 Обычная зона: разовая мелочь, без диспетчера"),
    BotCommand("exitzone", "🚪 Выйти из зоны → обычный режим"),
    BotCommand("stop",     "⏹ Остановить текущую задачу в рабочей зоне"),
]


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


def migrate_legacy():
    if DATA_FILE.exists():
        return
    data = default_data()
    if LEGACY_SESSION_FILE.exists():
        sid = LEGACY_SESSION_FILE.read_text().strip()
        if sid:
            data["sessions"]["mail"] = {
                "session_id": sid,
                "agent": "default",
                "work_dir": "/root",
            }
            data["state"]["session_id"] = sid
    save_data(data)
    logging.info("Migrated legacy session → 'mail'")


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


def run_claude(message: str, timeout: int = 300, chat_id: int | None = None) -> str:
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
        if is_zone and chat_id is not None:
            with _zone_lock:
                _running_zone_procs[chat_id] = proc
        try:
            try:
                out, err = proc.communicate(timeout=timeout)
                timed_out = False
            except subprocess.TimeoutExpired:
                _kill_proc_group(proc)
                out, err = proc.communicate()
                timed_out = True
        finally:
            if is_zone and chat_id is not None:
                with _zone_lock:
                    _running_zone_procs.pop(chat_id, None)
        return out, err, timed_out

    def _check_stopped() -> bool:
        if not (is_zone and chat_id is not None):
            return False
        with _zone_lock:
            stopped = chat_id in _zone_stop_requested
            _zone_stop_requested.discard(chat_id)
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

def is_allowed(update: Update) -> bool:
    allowed = update.effective_user.id in ALLOWED_USER_IDS
    if not allowed:
        logging.info(f"DENIED user_id={update.effective_user.id} username={update.effective_user.username}")
    return allowed


def split_message(text: str, limit: int = 4000) -> list[str]:
    parts = []
    while len(text) > limit:
        i = text.rfind("\n", 0, limit)
        if i == -1:
            i = limit
        parts.append(text[:i])
        text = text[i:].lstrip("\n")
    parts.append(text)
    return parts


async def send_parts(update: Update, text: str):
    for part in split_message(text):
        await update.message.reply_text(part)


async def run_zone_aware(update: Update, context: ContextTypes.DEFAULT_TYPE, message: str) -> str:
    """Выполняет run_claude. Если сейчас активна
    тяжёлая зона — шлёт периодические "ещё работаю" и даёт остановить задачу
    кнопкой/словом "стоп", без обычного таймаута."""
    data = load_data()
    work_dir = data["state"].get("work_dir")
    is_zone = work_dir in (CODEZONE_DIR,)
    loop = asyncio.get_running_loop()

    if not is_zone:
        return await loop.run_in_executor(None, run_claude, message)

    chat_id = update.effective_chat.id
    hb_msg = await update.message.reply_text(
        "⏳ Работаю над задачей…", reply_markup=STOP_KEYBOARD, disable_notification=True,
    )

    async def _heartbeat():
        elapsed = 0
        while True:
            await asyncio.sleep(HEARTBEAT_INTERVAL)
            elapsed += HEARTBEAT_INTERVAL
            try:
                await context.bot.send_message(
                    chat_id, f"⏳ ещё работаю… ({elapsed // 60} мин)",
                    reply_markup=STOP_KEYBOARD, disable_notification=True,
                )
            except Exception:
                logging.exception("heartbeat")

    hb_task = asyncio.create_task(_heartbeat())
    try:
        response = await loop.run_in_executor(None, run_claude, message, ZONE_SAFETY_TIMEOUT, chat_id)
    finally:
        hb_task.cancel()
        try:
            await hb_msg.delete()
        except Exception:
            pass
    return response


async def handle_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if stop_zone_task(chat_id):
        await update.message.reply_text("⏹ Останавливаю текущую задачу…")
    else:
        await update.message.reply_text("Сейчас ничего не выполняется.")


def parse_kv(raw_args: list[str]) -> dict:
    """Parse key=value pairs: system="..." model=... dir=... allow=T1,T2 deny=T1"""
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
    lines = [f"*{name}*"]
    lines.append(f"  dir: `{agent.get('work_dir', '/root')}`")
    if m := agent.get("model"):
        lines.append(f"  model: `{m}`")
    if s := agent.get("system_prompt"):
        preview = s[:100] + "…" if len(s) > 100 else s
        lines.append(f"  system: _{preview}_")
    if a := agent.get("allowed_tools"):
        lines.append(f"  allow: `{', '.join(a)}`")
    if d := agent.get("disallowed_tools"):
        lines.append(f"  deny: `{', '.join(d)}`")
    return "\n".join(lines)


# ── Command handlers ──────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    await update.message.reply_text(
        "👋 *Claude Code Bot*\n\nПиши команды или вопросы. /help — список команд.",
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    await update.message.reply_text("Клавиатура активна.", reply_markup=MAIN_KEYBOARD)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    await update.message.reply_text("Выбери команду:", reply_markup=COMMANDS_KEYBOARD)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    data = load_data()
    state = data["state"]
    agent_name = state.get("agent", "default")
    agent = data["agents"].get(agent_name, {})

    sid = state.get("session_id")
    sid_str = f"`{sid[:8]}…`" if sid else "нет"
    model = state.get("model") or agent.get("model") or "по умолчанию"
    work_dir = state.get("work_dir") or agent.get("work_dir") or "/root"
    system = state.get("system_prompt") or agent.get("system_prompt")
    system_str = ((system[:80] + "…") if len(system) > 80 else system) if system else "нет"

    text = (
        f"📊 *Статус*\n\n"
        f"Агент: `{agent_name}`\n"
        f"Сессия: {sid_str}\n"
        f"Модель: `{model}`\n"
        f"Dir: `{work_dir}`\n"
        f"System: _{system_str}_"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    data = load_data()
    data["state"]["session_id"] = None
    save_data(data)
    await update.message.reply_text("🔄 Новая сессия начата.")


async def cmd_save(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    if not context.args:
        await update.message.reply_text("Использование: `/save <name>`", parse_mode="Markdown")
        return
    name = context.args[0]
    data = load_data()
    sid = data["state"].get("session_id")
    if not sid:
        await update.message.reply_text("❌ Нет активной сессии.")
        return
    data["sessions"][name] = {
        "session_id": sid,
        "agent": data["state"].get("agent", "default"),
        "work_dir": data["state"].get("work_dir", "/root"),
    }
    save_data(data)
    await update.message.reply_text(f"✅ Сессия сохранена как `{name}`.", parse_mode="Markdown")


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    if not context.args:
        await update.message.reply_text("Использование: `/resume <name>`", parse_mode="Markdown")
        return
    name = context.args[0]
    data = load_data()
    sess = data["sessions"].get(name)
    if not sess:
        await update.message.reply_text(f"❌ Сессия `{name}` не найдена.", parse_mode="Markdown")
        return
    data["state"]["session_id"] = sess["session_id"]
    data["state"]["agent"] = sess.get("agent", "default")
    data["state"]["work_dir"] = sess.get("work_dir", "/root")
    data["state"]["model"] = None
    data["state"]["system_prompt"] = None
    save_data(data)
    await update.message.reply_text(f"✅ Восстановлена сессия `{name}`.", parse_mode="Markdown")


async def cmd_sessions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    data = load_data()
    sessions = data.get("sessions", {})
    if not sessions:
        await update.message.reply_text("Нет сохранённых сессий.")
        return
    current_sid = data["state"].get("session_id")
    lines = ["*Сохранённые сессии:*"]
    for name, sess in sessions.items():
        active = " ← текущая" if sess.get("session_id") == current_sid else ""
        lines.append(f"• `{name}` [{sess.get('agent', 'default')}]{active}")
    lines.append("")
    lines.append("Переключиться: `/resume <имя>`")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def cmd_agent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    args = context.args
    if not args:
        await update.message.reply_text(
            "Подкоманды: `list` `create` `use` `show` `edit` `delete`",
            parse_mode="Markdown",
        )
        return

    sub = args[0].lower()
    data = load_data()

    if sub == "list":
        agents = data.get("agents", {})
        current = data["state"].get("agent", "default")
        lines = ["*Агенты:*"]
        for name in agents:
            marker = " ← активный" if name == current else ""
            lines.append(f"• `{name}`{marker}")
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")

    elif sub == "create":
        if len(args) < 2:
            await update.message.reply_text(
                'Использование: `/agent create <name> [system="..." model=... dir=... allow=T1,T2 deny=T1,T2]`',
                parse_mode="Markdown",
            )
            return
        name = args[1]
        if name in data["agents"]:
            await update.message.reply_text(
                f"❌ Агент `{name}` уже существует. Используй `/agent edit`.", parse_mode="Markdown"
            )
            return
        try:
            raw_args = shlex.split(update.message.text)[3:]
        except ValueError:
            raw_args = args[2:]
        config = {
            "system_prompt": None, "model": None, "work_dir": "/root",
            "allowed_tools": [], "disallowed_tools": [],
        }
        config.update(parse_kv(raw_args))
        data["agents"][name] = config
        save_data(data)
        await update.message.reply_text(
            f"✅ Агент создан.\n\n{fmt_agent(name, config)}", parse_mode="Markdown"
        )

    elif sub == "use":
        if len(args) < 2:
            await update.message.reply_text("Использование: `/agent use <name>`", parse_mode="Markdown")
            return
        name = args[1]
        if name not in data["agents"]:
            await update.message.reply_text(f"❌ Агент `{name}` не найден.", parse_mode="Markdown")
            return
        agent = data["agents"][name]
        data["state"].update({
            "agent": name,
            "session_id": None,
            "work_dir": agent.get("work_dir", "/root"),
            "model": None,
            "system_prompt": None,
        })
        save_data(data)
        await update.message.reply_text(
            f"✅ Переключён на агент `{name}`. Новая сессия начата.", parse_mode="Markdown"
        )

    elif sub == "show":
        name = args[1] if len(args) > 1 else data["state"].get("agent", "default")
        if name not in data["agents"]:
            await update.message.reply_text(f"❌ Агент `{name}` не найден.", parse_mode="Markdown")
            return
        await update.message.reply_text(fmt_agent(name, data["agents"][name]), parse_mode="Markdown")

    elif sub == "edit":
        if len(args) < 2:
            await update.message.reply_text("Использование: `/agent edit <name> [params]`", parse_mode="Markdown")
            return
        name = args[1]
        if name not in data["agents"]:
            await update.message.reply_text(f"❌ Агент `{name}` не найден.", parse_mode="Markdown")
            return
        try:
            raw_args = shlex.split(update.message.text)[3:]
        except ValueError:
            raw_args = args[2:]
        updates = parse_kv(raw_args)
        if not updates:
            await update.message.reply_text(
                'Укажи параметры: `system="..." model=... dir=... allow=... deny=...`',
                parse_mode="Markdown",
            )
            return
        data["agents"][name].update(updates)
        save_data(data)
        await update.message.reply_text(
            f"✅ Агент обновлён.\n\n{fmt_agent(name, data['agents'][name])}", parse_mode="Markdown"
        )

    elif sub == "delete":
        if len(args) < 2:
            await update.message.reply_text("Использование: `/agent delete <name>`", parse_mode="Markdown")
            return
        name = args[1]
        if name == "default":
            await update.message.reply_text("❌ Нельзя удалить агент `default`.", parse_mode="Markdown")
            return
        if name not in data["agents"]:
            await update.message.reply_text(f"❌ Агент `{name}` не найден.", parse_mode="Markdown")
            return
        del data["agents"][name]
        if data["state"].get("agent") == name:
            data["state"]["agent"] = "default"
        save_data(data)
        await update.message.reply_text(f"✅ Агент `{name}` удалён.", parse_mode="Markdown")

    else:
        await update.message.reply_text(f"❌ Неизвестная подкоманда: `{sub}`", parse_mode="Markdown")


async def cmd_model(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    data = load_data()
    if not context.args:
        agent = data["agents"].get(data["state"].get("agent", "default"), {})
        current = data["state"].get("model") or agent.get("model") or "по умолчанию"
        await update.message.reply_text(
            f"Текущая модель: `{current}`\nИспользование: `/model <name>`", parse_mode="Markdown"
        )
        return
    model = context.args[0]
    data["state"]["model"] = model
    save_data(data)
    await update.message.reply_text(f"✅ Модель сессии: `{model}`", parse_mode="Markdown")


async def cmd_system(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    data = load_data()
    if not context.args:
        agent = data["agents"].get(data["state"].get("agent", "default"), {})
        current = data["state"].get("system_prompt") or agent.get("system_prompt") or "нет"
        await update.message.reply_text(f"System prompt: _{current}_", parse_mode="Markdown")
        return
    prompt = " ".join(context.args)
    data["state"]["system_prompt"] = prompt
    save_data(data)
    await update.message.reply_text("✅ Системный промпт установлен для текущей сессии.")


async def cmd_cd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    data = load_data()
    if not context.args:
        await update.message.reply_text(
            f"Текущая директория: `{data['state'].get('work_dir', '/root')}`\nИспользование: `/cd <path>`",
            parse_mode="Markdown",
        )
        return
    path = context.args[0]
    if not os.path.isdir(path):
        await update.message.reply_text(f"❌ Директория не существует: `{path}`", parse_mode="Markdown")
        return
    data["state"]["work_dir"] = path
    save_data(data)
    await update.message.reply_text(f"✅ Рабочая директория: `{path}`", parse_mode="Markdown")


async def cmd_tools(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    data = load_data()
    agent_name = data["state"].get("agent", "default")
    agent = data["agents"].get(agent_name, {})
    args = context.args

    if not args or args[0] == "show":
        allowed = agent.get("allowed_tools", [])
        disallowed = agent.get("disallowed_tools", [])
        text = (
            f"*Инструменты агента `{agent_name}`:*\n"
            f"Разрешены: {', '.join(f'`{t}`' for t in allowed) or 'все'}\n"
            f"Запрещены: {', '.join(f'`{t}`' for t in disallowed) or 'нет'}"
        )
        await update.message.reply_text(text, parse_mode="Markdown")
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
        await update.message.reply_text(f"✅ `{tool}` добавлен в разрешённые.", parse_mode="Markdown")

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
        await update.message.reply_text(f"✅ `{tool}` добавлен в запрещённые.", parse_mode="Markdown")

    elif sub == "reset":
        agent["allowed_tools"] = []
        agent["disallowed_tools"] = []
        data["agents"][agent_name] = agent
        save_data(data)
        await update.message.reply_text("✅ Инструменты сброшены (все разрешены).")

    else:
        await update.message.reply_text(
            "Подкоманды: `show` `allow <tool>` `deny <tool>` `reset`", parse_mode="Markdown"
        )


async def cmd_zone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    stop_zone_task(update.message.chat_id)  # переключение зоны обрывает фоновую задачу прошлой
    data = load_data()
    data["state"]["agent"] = "default"
    data["state"]["work_dir"] = CODEZONE_DIR
    data["state"]["session_id"] = None
    data["state"]["system_prompt"] = None
    save_data(data)

    task = " ".join(context.args) if context.args else None
    if task:
        await update.message.reply_text("🔧 Рабочая зона активна. Передаю задачу диспетчеру...")
        try:
            response = await run_zone_aware(update, context, task)
        except Exception as e:
            await update.message.reply_text(f"❌ {e}")
            return
        await send_parts(update, response)
    else:
        await update.message.reply_text(
            "🔧 *Рабочая зона активна*\n\n"
            "Я — диспетчер. Опиши задачу — подберу нужных агентов и скиллы.\n\n"
            "Без лимита времени: можно остановить в любой момент словом «стоп» или /stop.\n\n"
            "Выход: /exitzone",
            parse_mode="Markdown",
        )


async def cmd_analyst(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    stop_zone_task(update.message.chat_id)  # переключение зоны обрывает фоновую задачу прошлой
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

    task = " ".join(context.args) if context.args else None
    if task:
        await update.message.reply_text("👔 Зона аналитика активна. Обдумываю идею...")
        loop = asyncio.get_running_loop()
        try:
            response = await loop.run_in_executor(None, run_claude, task)
        except Exception as e:
            await update.message.reply_text(f"❌ {e}")
            return
        await send_parts(update, response)
    else:
        await update.message.reply_text(
            "👔 *Зона аналитика активна*\n\n"
            "Расскажи идею — обсудим не спеша, вопрос за вопросом, и соберём ТЗ.\n\n"
            "Выход: /exitzone",
            parse_mode="Markdown",
        )


async def cmd_simple(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    stop_zone_task(update.message.chat_id)  # переключение зоны обрывает фоновую задачу прошлой
    data = load_data()
    data["state"]["agent"] = "default"
    data["state"]["work_dir"] = SIMPLEZONE_DIR
    data["state"]["session_id"] = None
    data["state"]["system_prompt"] = None
    save_data(data)

    task = " ".join(context.args) if context.args else None
    if task:
        await update.message.reply_text("🧩 Обычная зона активна. Делаю...")
        loop = asyncio.get_running_loop()
        try:
            response = await loop.run_in_executor(None, run_claude, task)
        except Exception as e:
            await update.message.reply_text(f"❌ {e}")
            return
        await send_parts(update, response)
    else:
        await update.message.reply_text(
            "🧩 *Обычная зона активна*\n\n"
            "Сюда — не проекты, а разовая мелочь: посмотреть лог, дёрнуть команду, "
            "поправить файл, что-то объяснить. Без диспетчера и без команды агентов.\n\n"
            "Для полноценной разработки — 🔧 Рабочая зона.\n"
            "Выход: /exitzone",
            parse_mode="Markdown",
        )


async def cmd_exitzone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    stop_zone_task(update.message.chat_id)  # выход из зоны обрывает её фоновую задачу
    data = load_data()
    data["state"]["agent"] = "default"
    data["state"]["work_dir"] = "/root"
    data["state"]["session_id"] = None
    data["state"]["system_prompt"] = None
    save_data(data)
    await update.message.reply_text("✅ Обычный режим. Зона отключена.")


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query.from_user.id not in ALLOWED_USER_IDS:
        await query.answer("⛔ Доступ запрещён")
        return
    await query.answer()
    fake = FakeUpdate(query)
    data = query.data

    if data == "status":
        await cmd_status(fake, context)
    elif data == "new":
        await cmd_new(fake, context)
    elif data == "sessions":
        await cmd_sessions(fake, context)
    elif data == "agent":
        context.args = ["list"]
        await cmd_agent(fake, context)
    elif data == "tools":
        context.args = ["show"]
        await cmd_tools(fake, context)
    elif data == "cd":
        context.args = []
        await cmd_cd(fake, context)
    elif data == "model":
        context.args = []
        await cmd_model(fake, context)
    elif data == "zone":
        context.args = []
        await cmd_zone(fake, context)
    elif data == "analyst":
        context.args = []
        await cmd_analyst(fake, context)
    elif data == "simple":
        context.args = []
        await cmd_simple(fake, context)
    elif data == "zone_stop":
        chat_id = query.message.chat.id
        if stop_zone_task(chat_id):
            await context.bot.send_message(chat_id, "⏹ Останавливаю текущую задачу…")
        else:
            await context.bot.send_message(chat_id, "Сейчас ничего не выполняется.")


# ── Media handlers ────────────────────────────────────────────────────────────

BUTTON_ROUTES = {
    "📊 Статус":           cmd_status,
    "🔄 Новая":            cmd_new,
    "🔄 Новая сессия":     cmd_new,
    "💾 Сессии":           cmd_sessions,
    "🤖 Агенты":           cmd_agent,
    "🛠 Инструменты":      cmd_tools,
    "📁 Директория":       cmd_cd,
    "🧠 Модель":           cmd_model,
    "📝 Промпт":           cmd_system,
    "📝 Системный промпт": cmd_system,
    "🔧 Рабочая зона":     cmd_zone,
    "👔 Аналитик":         cmd_analyst,
    "🧩 Обычная зона":     cmd_simple,
    "🚪 Выйти":            cmd_exitzone,
    "🚪 Выйти из зоны":    cmd_exitzone,
    "❓ Помощь":           cmd_help,
}


async def handle_webapp_data(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    data = update.message.web_app_data.data
    # Route the command from web app same as keyboard buttons
    handler = BUTTON_ROUTES.get(data)
    if handler:
        await handler(update, context)
    else:
        await update.message.reply_text(f"Получено из меню: {data}")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        await update.message.reply_text("⛔ Доступ запрещён")
        return

    text = update.message.text or ""

    # Если только что предлагали сжать контекст — проверяем слово «сжать» ДО
    # всего остального и НЕ выполняем это сообщение как задачу.
    data = load_data()
    if data["state"].get("pending_compact"):
        if text.lower().strip() in COMPACT_YES:
            await update.message.reply_text("📦 Сжимаю контекст...", disable_notification=True)
            loop = asyncio.get_running_loop()
            note = await loop.run_in_executor(None, run_compact_only)
            await update.message.reply_text(note)
            return
        data["state"]["pending_compact"] = False
        save_data(data)
        # другое сообщение — тихо снимаем вопрос и обрабатываем сообщение как обычно

    if text in BUTTON_ROUTES:
        await BUTTON_ROUTES[text](update, context)
        return

    if text.lower().strip() in ZONE_TRIGGERS:
        await cmd_zone(update, context)
        return

    if text.lower().strip() in SIMPLE_TRIGGERS:
        await cmd_simple(update, context)
        return

    if text.strip().lower() in STOP_WORDS:
        await handle_stop(update, context)
        return

    data = load_data()
    if data["state"].get("work_dir") in (CODEZONE_DIR,):
        try:
            response = await run_zone_aware(update, context, update.message.text)
        except Exception as e:
            logging.exception("handle_message zone")
            await update.message.reply_text(f"❌ {e}")
            return
        await send_parts(update, response)
        return

    waiting_msg = await update.message.reply_text("⏳ Выполняю...", disable_notification=True)
    loop = asyncio.get_running_loop()
    try:
        response = await loop.run_in_executor(None, run_claude, update.message.text)
    except Exception as e:
        logging.exception("handle_message")
        await waiting_msg.edit_text(f"❌ {e}")
        return
    await waiting_msg.delete()
    await send_parts(update, response)


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return

    waiting_msg = await update.message.reply_text("🎤 Распознаю голос...", disable_notification=True)
    voice_file = await context.bot.get_file(update.message.voice.file_id)

    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
        tmp_path = tmp.name
    await voice_file.download_to_drive(tmp_path)

    loop = asyncio.get_running_loop()
    try:
        import whisper
        text = await loop.run_in_executor(
            None,
            lambda: whisper.load_model("small").transcribe(tmp_path, language="ru")["text"].strip(),
        )
        await waiting_msg.edit_text(f"🎤 «{text}»\n\n⏳ Выполняю...")
    except Exception as e:
        logging.exception("handle_voice")
        await waiting_msg.edit_text(f"❌ {e}")
        os.unlink(tmp_path)
        return
    os.unlink(tmp_path)

    try:
        response = await run_zone_aware(update, context, text)
    except Exception as e:
        await waiting_msg.edit_text(f"❌ {e}")
        return

    await waiting_msg.delete()
    await send_parts(update, response)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return

    waiting_msg = await update.message.reply_text("🖼 Обрабатываю фото...", disable_notification=True)
    photo_file = await context.bot.get_file(update.message.photo[-1].file_id)

    with tempfile.NamedTemporaryFile(suffix=".jpg", dir="/tmp", delete=False) as tmp:
        tmp_path = tmp.name
    await photo_file.download_to_drive(tmp_path)

    caption = update.message.caption or ""
    message = f"{caption}\n\nФото сохранено: {tmp_path}".strip()

    try:
        response = await run_zone_aware(update, context, message)
    except Exception as e:
        await waiting_msg.edit_text(f"❌ {e}")
        return

    await waiting_msg.delete()
    await send_parts(update, response)


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return

    waiting_msg = await update.message.reply_text("📎 Получаю файл...", disable_notification=True)
    doc = update.message.document
    file = await context.bot.get_file(doc.file_id)

    safe_name = Path(doc.file_name or "file").name
    save_path = f"/tmp/{safe_name}"
    await file.download_to_drive(save_path)

    caption = update.message.caption or ""
    message = f"{caption}\n\nФайл сохранён: {save_path}".strip()

    try:
        response = await run_zone_aware(update, context, message)
    except Exception as e:
        await waiting_msg.edit_text(f"❌ {e}")
        return

    await waiting_msg.delete()
    await send_parts(update, response)


# ── Main ──────────────────────────────────────────────────────────────────────

async def post_init(app):
    await app.bot.set_my_commands(BOT_COMMANDS)


def main():
    if not BOT_TOKEN:
        raise SystemExit("❌ Укажи BOT_TOKEN в .env файле")
    if not ALLOWED_USER_IDS:
        raise SystemExit("❌ Укажи ALLOWED_USER_ID в .env файле")
    migrate_legacy()
    # concurrent_updates=True — иначе входящее "стоп" не обработается, пока
    # предыдущий хэндлер (зависший в run_in_executor на claude) не завершится.
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .concurrent_updates(True)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu",  cmd_menu))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("save", cmd_save))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("sessions", cmd_sessions))
    app.add_handler(CommandHandler("agent", cmd_agent))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(CommandHandler("system", cmd_system))
    app.add_handler(CommandHandler("cd", cmd_cd))
    app.add_handler(CommandHandler("tools", cmd_tools))
    app.add_handler(CommandHandler("zone", cmd_zone))
    app.add_handler(CommandHandler("analyst", cmd_analyst))
    app.add_handler(CommandHandler("simple", cmd_simple))
    app.add_handler(CommandHandler("exitzone", cmd_exitzone))
    app.add_handler(CommandHandler("stop", handle_stop))
    # Любая "/команда", не пойманная обработчиками выше (например, начало
    # пути/лога вроде "/var/log/..." или просто опечатка) — не игнорируем и
    # не ругаемся, а отправляем как обычное сообщение боту.
    app.add_handler(MessageHandler(filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, handle_webapp_data))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))

    print("Бот запущен")
    app.run_polling()


if __name__ == "__main__":
    main()
