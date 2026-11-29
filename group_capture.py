"""
Групповые чаты Telegram: отлов задач из переписки с подтверждением.

/bind <название> — создатель группы в приложении привязывает к ней этот чат; /unbind — отвязывает.
Дальше бот читает сообщения ТОЛЬКО участников этой группы и только в привязанном чате; найдя задачу, отвечает
«Добавить?». Без нажатия ничего не создаётся. Остальные чаты и люди — тишина, их тексты никуда не уходят.
/task <текст> (или ответом на сообщение) — то же вручную, /tasks — открытые задачи этой группы.
Чтобы бот видел обычные сообщения: BotFather → /setprivacy → Disable, затем добавить бота в чат заново.
Личные задачи, деньги и ссылки в группу не попадают. В логи не пишем тексты сообщений.
"""
import asyncio
import logging
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

import groups_service
import i18n
import task_service
import users_service
from database import supabase
from i18n import tr
from models import TaskCreate

logger = logging.getLogger(__name__)

MIN_LENGTH, MAX_LENGTH = 10, 2000
MAX_TASKS = 3
CALLS_PER_MINUTE = 15          # на один чат: бурная переписка не должна съесть лимит Groq
PENDING_TTL = 24 * 3600        # предложения в памяти процесса; после перезапуска сервиса «устарели»
_pending: dict[str, dict] = {}
_calls: dict[int, list] = {}


def _member(tg_user, group: dict) -> dict | None:
    """Пользователь JulYera, который состоит в этой группе и не отключён."""
    if not tg_user or getattr(tg_user, "is_bot", False):
        return None
    user = users_service.get_by_telegram_id(tg_user.id)
    if not user or user.get("blocked") or user["id"] not in groups_service.member_ids(group["id"]):
        return None
    i18n.use_for(user, getattr(tg_user, "language_code", None))
    return user


def _context(update: Update) -> tuple[dict | None, dict | None]:
    group = groups_service.by_telegram_chat(update.effective_chat.id)
    user = _member(update.effective_user, group) if group else None
    return (group, user) if user else (None, None)


def _allowed_call(chat_id: int) -> bool:
    now = time.time()
    recent = [t for t in _calls.get(chat_id, []) if now - t < 60]
    allowed = len(recent) < CALLS_PER_MINUTE
    _calls[chat_id] = recent + [now] if allowed else recent
    return allowed


def _find(text: str, author: dict, group: dict) -> list[TaskCreate]:
    import groq_client
    raw = groq_client.detect_group_tasks(text, author.get("name") or "", users_service.timezone_of(author["id"]))
    found = []
    for item in raw[:MAX_TASKS]:
        try:
            found.append(TaskCreate(task=str(item.get("task") or "").strip(), deadline=item.get("deadline") or None,
                                    category=group["name"], group_id=group["id"]))
        except Exception:
            continue
    return [t for t in found if t.task]


def _line(title: str, deadline) -> str:
    if not deadline:
        return f"• {title}"
    when = str(deadline).replace("T", " ")
    day, clock = when[:10], when[11:16]
    return f"• {title} — {day[8:10]}.{day[5:7]}" + ("" if clock in ("", "23:59") else f" {clock}")


async def _propose(message, chat_id: int, text: str, author: dict, group: dict) -> bool | None:
    """True — предложил, False — задач нет, None — не получилось разобрать (или лимит)."""
    if not _allowed_call(chat_id):
        return None
    try:
        found = await asyncio.to_thread(_find, text, author, group)
    except Exception as exc:
        logger.warning("Разбор сообщения группы не удался: %s", type(exc).__name__)
        return None
    if not found:
        return False
    now = time.time()
    for key in [k for k, v in _pending.items() if now - v["at"] > PENDING_TTL]:
        _pending.pop(key, None)
    token = secrets.token_hex(4)
    _pending[token] = {"chat_id": chat_id, "group_id": group["id"], "author_id": author["id"], "tasks": found, "at": now}
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(tr("✅ Добавить"), callback_data=f"gc:a:{token}"),
                                    InlineKeyboardButton(tr("✖️ Нет"), callback_data=f"gc:x:{token}")]])
    lines = [tr("📌 Похоже на задачу:")] + [_line(t.task, t.deadline.isoformat() if t.deadline else None) for t in found]
    await message.reply_text("\n".join(lines), reply_markup=markup, do_quote=True)
    return True


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if getattr(message, "via_bot", None) or getattr(message, "forward_origin", None):
        return
    text = (message.text or "").strip()
    if not MIN_LENGTH <= len(text) <= MAX_LENGTH or len(text.split()) < 2:
        return
    group, user = _context(update)
    if group:
        await _propose(message, update.effective_chat.id, text, user, group)


async def task_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    group, user = _context(update)
    if not group:
        return
    message = update.message
    parts = (message.text or "").split(maxsplit=1)
    text = parts[1].strip() if len(parts) > 1 else ""
    quoted = getattr(message, "reply_to_message", None)
    author = user
    if not text and quoted and getattr(quoted, "text", None):
        original = _member(getattr(quoted, "from_user", None), group)
        if not original:  # чужие сообщения (не участников группы) не разбираем
            i18n.use_for(user)
            await message.reply_text(tr("Это сообщение не от участника группы. Напишите задачу после /task."))
            return
        text, author = quoted.text.strip(), original
        i18n.use_for(user)
    if not text:
        await message.reply_text(tr("Напишите задачу после /task или ответьте этой командой на сообщение."))
        return
    result = await _propose(message, update.effective_chat.id, text[:MAX_LENGTH], author, group)
    if result is False:
        await message.reply_text(tr("Задач в этом тексте не нашёл."))
    elif result is None:
        await message.reply_text(tr("Не получилось разобрать текст, попробуйте ещё раз."))


async def tasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    group, _ = _context(update)
    if not group:
        return
    rows = supabase.table("tasks").select("*").eq("group_id", group["id"]).execute().data
    copies: dict[str, list] = {}
    for row in rows:
        copies.setdefault(row.get("shared_id") or row["id"], []).append(row)
    lines = []
    for same in copies.values():
        done = sum(1 for r in same if r.get("status") == "Done")
        if done == len(same) or (done and group.get("tick_all", True)):
            continue
        mark = f" ({done}/{len(same)})" if done else ""
        lines.append((str(same[0].get("deadline") or "9999"), _line(same[0]["task"], same[0].get("deadline")) + mark))
    if not lines:
        await update.message.reply_text(tr("Активных задач нет 🎉"))
        return
    await update.message.reply_text("\n".join([tr("Активные задачи:")] + [t for _, t in sorted(lines)][:40]))


async def bind_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tg_user = update.effective_user
    user = users_service.get_by_telegram_id(tg_user.id)
    if not user or user.get("blocked"):
        return
    i18n.use_for(user, getattr(tg_user, "language_code", None))
    chat_id = update.effective_chat.id
    reply = update.message.reply_text
    current = groups_service.by_telegram_chat(chat_id)
    if current:
        await reply(tr("Этот чат уже привязан. Сначала /unbind (это может создатель группы)."))
        return
    name = " ".join((update.message.text or "").split()[1:]).casefold()
    # Названия своих групп в чат не выводим: их увидели бы все.
    own = [g for g in groups_service.list_groups(user["id"]) if g["owner"] and g["name"].casefold() == name]
    if len(own) != 1:
        await reply(tr("Напишите /bind и точное название группы, которую вы создали в приложении JulYera."))
        return
    try:
        groups_service.bind_telegram_chat(own[0]["id"], user["id"], chat_id)
    except Exception as exc:
        logger.warning("Чат не привязан: %s", type(exc).__name__)
        await reply(tr("Не получилось привязать чат, попробуйте позже."))
        return
    await reply(tr("🔗 Чат привязан к группе «{0}».\nЯ читаю сообщения участников этой группы и отправляю их текст "
                   "на разбор ИИ (Groq). Найду задачу — спрошу, добавить ли.\n/tasks — задачи группы, /unbind — отключить.",
                   own[0]["name"]))


async def unbind_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    group, user = _context(update)
    if not group:
        return
    if group["owner_id"] != user["id"]:
        await update.message.reply_text(tr("Это может только создатель группы"))
        return
    groups_service.bind_telegram_chat(group["id"], user["id"], None)
    await update.message.reply_text(tr("Чат отвязан. Сообщения я здесь больше не разбираю."))


async def decision(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """«Добавить / Нет»: решает любой участник привязанной группы."""
    query = update.callback_query
    _, choice, token = query.data.split(":", 2)
    pending = _pending.get(token)
    chat = getattr(query.message, "chat", None)
    group = groups_service.by_telegram_chat(chat.id) if chat else None
    if not pending or not group or pending["chat_id"] != chat.id or pending["group_id"] != group["id"]:
        await query.answer(tr("Предложение устарело"))
        return
    user = _member(query.from_user, group)
    if not user:
        await query.answer(tr("Это могут только участники группы"), show_alert=True)
        return
    _pending.pop(token, None)  # до создания: двойное нажатие не создаст дубль
    await query.answer()
    if choice == "x":
        await query.edit_message_text(tr("Не добавляю."))
        return
    members = groups_service.member_ids(group["id"])
    creator = pending["author_id"] if pending["author_id"] in members else user["id"]
    lines = []
    for payload in pending["tasks"]:
        try:
            task = task_service.create_task(payload, creator)
        except Exception as exc:
            logger.warning("Задача из чата не создана: %s", type(exc).__name__)
            continue
        lines.append(_line(task["task"], task.get("deadline")))
    await query.edit_message_text("\n".join([tr("✅ Добавил в группу:")] + lines) if lines
                                  else tr("Не получилось добавить задачи."))


def register(app: Application) -> None:
    groups = filters.ChatType.GROUPS & filters.UpdateType.MESSAGE
    for command, callback in (("bind", bind_command), ("unbind", unbind_command),
                              ("task", task_command), ("tasks", tasks_command)):
        app.add_handler(CommandHandler(command, callback, filters=groups))
    app.add_handler(CallbackQueryHandler(decision, pattern=r"^gc:[ax]:[0-9a-f]{8}$"))
    app.add_handler(MessageHandler(groups & filters.TEXT & ~filters.COMMAND, on_text))
