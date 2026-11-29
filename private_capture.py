"""
Личные переписки, подключённые через автоматизацию чатов Telegram (миграция 020).

ГЛАВНОЕ: бот никогда не пишет в саму переписку — не использует reply_text у business_message и не передаёт
business_connection_id. Все вопросы идут только владельцу подключения в его чат с ботом.
Пока владелец не включил отслеживание конкретного чата, тексты из него никуда не уходят и не сохраняются
(запоминаем только id и имя собеседника, когда владелец отвечает на вопрос). Задача создаётся после «Добавить».
/watch — список чатов, включить или выключить. Подключаться может только одобренный пользователь JulYera.
Нужно: BotFather → Secretary Mode (Business Mode), миграция 020. В логи не пишем тексты и имена.
"""
import asyncio
import logging
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, BusinessConnectionHandler, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import categories_service
import group_capture
import groups_service
import i18n
import task_service
import users_service
from database import supabase
from i18n import tr
from models import TaskCreate

logger = logging.getLogger(__name__)

TABLE = "private_watch"
CONNECTION_TTL = 600
ASK_TTL = 24 * 3600
GROUPS_SHOWN = 8
_connections: dict[str, tuple] = {}  # id подключения → (Telegram-id владельца, включено, когда узнали)
_asks: dict[str, dict] = {}          # вопрос «отслеживать этот чат?»
_pending: dict[str, dict] = {}       # предложенные задачи


def _prune(store: dict, ttl: int) -> None:
    now = time.time()
    for key in [k for k, v in store.items() if now - v["at"] > ttl]:
        store.pop(key, None)


def _approved(tg_id: int) -> dict | None:
    user = users_service.get_by_telegram_id(tg_id)
    if not user or user.get("blocked"):
        return None
    i18n.use_for(user)
    return user


async def _owner_id(bot, connection_id: str) -> int | None:
    cached = _connections.get(connection_id)
    if not cached or time.time() - cached[2] > CONNECTION_TTL:
        try:
            connection = await bot.get_business_connection(connection_id)
        except Exception as exc:
            logger.warning("Подключение чатов не получено: %s", type(exc).__name__)
            return None
        cached = _connections[connection_id] = (connection.user.id, connection.is_enabled, time.time())
    return cached[0] if cached[1] else None


def _watch_row(user_id: str, chat_id: int) -> dict | None:
    rows = supabase.table(TABLE).select("*").eq("user_id", user_id).eq("chat_id", chat_id).execute().data
    return rows[0] if rows else None


def _save_watch(user_id: str, chat_id: int, title: str, enabled: bool, group_id: str | None) -> None:
    values = {"title": title, "enabled": enabled, "group_id": group_id}
    if _watch_row(user_id, chat_id):
        supabase.table(TABLE).update(values).eq("user_id", user_id).eq("chat_id", chat_id).execute()
    else:
        supabase.table(TABLE).insert({"user_id": user_id, "chat_id": chat_id, **values}).execute()


async def on_connection(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    connection = update.business_connection
    _connections[connection.id] = (connection.user.id, connection.is_enabled, time.time())
    user = _approved(connection.user.id)
    if not user:
        return
    text = (tr("🔌 Личные чаты подключены. В сами переписки я ничего не пишу.\nКогда в новом чате появится сообщение, "
               "я спрошу вас здесь, отслеживать ли его. Пока вы не согласились, текст никуда не отправляется.\n"
               "Управление: /watch") if connection.is_enabled
            else tr("Личные чаты отключены. Переписки я больше не читаю."))
    await context.bot.send_message(chat_id=connection.user.id, text=text)


def _chat_title(chat) -> str:
    name = " ".join(filter(None, [getattr(chat, "first_name", None), getattr(chat, "last_name", None)]))
    return (name or getattr(chat, "username", None) or str(chat.id))[:64]


async def _ask(bot, user: dict, owner: int, chat_id: int, title: str) -> None:
    """Один вопрос на чат в сутки. Названия своих групп видны только владельцу."""
    _prune(_asks, ASK_TTL)
    if any(a["owner"] == owner and a["chat_id"] == chat_id for a in _asks.values()):
        return
    token = secrets.token_hex(4)
    groups = groups_service.list_groups(user["id"])[:GROUPS_SHOWN]
    _asks[token] = {"owner": owner, "chat_id": chat_id, "title": title,
                    "groups": [g["id"] for g in groups], "at": time.time()}
    rows = [[InlineKeyboardButton(tr("✅ Задачи только мне"), callback_data=f"pw:{token}:me")]]
    rows += [[InlineKeyboardButton(tr("👥 В группу «{0}»", g["name"]), callback_data=f"pw:{token}:{i}")]
             for i, g in enumerate(groups)]
    rows.append([InlineKeyboardButton(tr("✖️ Не отслеживать"), callback_data=f"pw:{token}:no")])
    await bot.send_message(chat_id=owner, reply_markup=InlineKeyboardMarkup(rows), text=tr(
        "Отслеживать задачи в чате с {0}?\nЕсли да, тексты новых сообщений, ваших и собеседника, будут уходить "
        "на разбор ИИ (Groq). Предупредите собеседника.", title))


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.business_message
    if not message or message.chat.type != "private":
        return
    if message.via_bot or message.sender_business_bot or message.forward_origin:
        return
    sender = message.from_user
    if not sender or sender.is_bot:
        return
    text = (message.text or "").strip()
    if text.startswith("/") or not group_capture.MIN_LENGTH <= len(text) <= group_capture.MAX_LENGTH \
            or len(text.split()) < 2:
        return
    owner = await _owner_id(context.bot, message.business_connection_id)
    chat_id = message.chat.id
    if not owner or chat_id in (owner, context.bot.id):
        return
    user = _approved(owner)
    if not user:
        return
    try:
        watch = _watch_row(user["id"], chat_id)
    except Exception as exc:  # до миграции 020
        logger.warning("Отслеживание личных чатов недоступно: %s", type(exc).__name__)
        return
    title = _chat_title(message.chat)
    if watch is None:
        await _ask(context.bot, user, owner, chat_id, title)
        return
    if not watch["enabled"] or not group_capture._allowed_call(owner):
        return
    author = user.get("name") if sender.id == owner else title
    try:
        found = await asyncio.to_thread(_find, text, author or title, user)
    except Exception as exc:
        logger.warning("Разбор личного сообщения не удался: %s", type(exc).__name__)
        return
    if not found:
        return
    i18n.use_for(user)
    _prune(_pending, ASK_TTL)
    token = secrets.token_hex(4)
    _pending[token] = {"owner": owner, "chat_id": chat_id, "tasks": found, "at": time.time()}
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(tr("✅ Добавить"), callback_data=f"pc:a:{token}"),
                                    InlineKeyboardButton(tr("✖️ Нет"), callback_data=f"pc:x:{token}")]])
    lines = [tr("📌 Похоже на задачу (чат: {0}):", title)] + [group_capture._line(t, d) for t, d in found]
    await context.bot.send_message(chat_id=owner, text="\n".join(lines), reply_markup=markup)


def _find(text: str, author: str, user: dict) -> list[tuple]:
    import groq_client
    raw = groq_client.detect_group_tasks(text, author, users_service.timezone_of(user["id"]))
    found = []
    for item in raw[:group_capture.MAX_TASKS]:
        title, deadline = str(item.get("task") or "").strip(), item.get("deadline") or None
        if not title:
            continue
        try:
            TaskCreate(task=title, deadline=deadline, category="-")  # только проверка полей
        except Exception:
            continue
        found.append((title, deadline))
    return found


async def watch_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    _, token, choice = query.data.split(":", 2)
    ask = _asks.get(token)
    user = _approved(query.from_user.id)
    if not user or not ask or ask["owner"] != query.from_user.id:
        await query.answer(tr("Предложение устарело"))
        return
    await query.answer()
    group_id = None
    if choice.isdigit():
        index = int(choice)
        group_id = ask["groups"][index] if index < len(ask["groups"]) else None
        if not group_id or not groups_service.group_for_member(group_id, user["id"]):
            await query.edit_message_text(tr("Группа не найдена"))
            return
    _asks.pop(token, None)
    _save_watch(user["id"], ask["chat_id"], ask["title"], choice != "no", group_id)
    await query.edit_message_text(
        tr("Чат с {0} не отслеживаю. Включить: /watch", ask["title"]) if choice == "no"
        else tr("👀 Слежу за чатом с {0}, начиная со следующих сообщений. Выключить: /watch", ask["title"]))


async def decision(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    _, choice, token = query.data.split(":", 2)
    pending = _pending.get(token)
    user = _approved(query.from_user.id)
    if not user or not pending or pending["owner"] != query.from_user.id:
        await query.answer(tr("Предложение устарело"))
        return
    watch = _watch_row(user["id"], pending["chat_id"])
    _pending.pop(token, None)  # до создания: двойное нажатие не создаст дубль
    await query.answer()
    if choice == "x" or not watch:
        await query.edit_message_text(tr("Не добавляю."))
        return
    group = groups_service.group_for_member(watch["group_id"], user["id"]) if watch.get("group_id") else None
    if watch.get("group_id") and not group:
        await query.edit_message_text(tr("Группа не найдена"))
        return
    category = group["name"] if group else categories_service.fallback_name(user["id"])
    lines = []
    for title, deadline in pending["tasks"]:
        try:
            task = task_service.create_task(TaskCreate(task=title, deadline=deadline, category=category,
                                                       group_id=group["id"] if group else None), user["id"])
        except Exception as exc:
            logger.warning("Задача из личного чата не создана: %s", type(exc).__name__)
            continue
        lines.append(group_capture._line(task["task"], task.get("deadline")))
    await query.edit_message_text("\n".join([tr("Добавил:")] + lines) if lines
                                  else tr("Не получилось добавить задачи."))


def _watch_list(user: dict):
    rows = supabase.table(TABLE).select("*").eq("user_id", user["id"]).execute().data
    buttons = [[InlineKeyboardButton(("✅ " if r["enabled"] else "⬜️ ") + (r.get("title") or str(r["chat_id"])),
                                     callback_data=f"pl:{r['chat_id']}")]
               for r in sorted(rows, key=lambda r: (r.get("title") or "").lower())[:40]]
    return InlineKeyboardMarkup(buttons) if buttons else None


async def watch_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = _approved(update.effective_user.id)
    if not user:
        return
    try:
        markup = _watch_list(user)
    except Exception as exc:
        logger.warning("/watch: %s", type(exc).__name__)
        await update.message.reply_text(tr("Отслеживание личных чатов пока недоступно."))
        return
    await update.message.reply_text(
        tr("Личные чаты: ✅ — отслеживаю. Нажмите, чтобы включить или выключить.") if markup else
        tr("Пока нет ни одного чата. Подключите бота в Telegram: Настройки → Автоматизация чатов."),
        reply_markup=markup)


async def watch_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = _approved(query.from_user.id)
    row = _watch_row(user["id"], int(query.data.split(":", 1)[1])) if user else None
    if not row:
        await query.answer()
        return
    _save_watch(user["id"], row["chat_id"], row.get("title"), not row["enabled"], row.get("group_id"))
    await query.answer()
    await query.edit_message_reply_markup(reply_markup=_watch_list(user))


def register(app: Application) -> None:
    from telegram_handlers import private_only
    app.add_handler(BusinessConnectionHandler(on_connection))
    app.add_handler(MessageHandler(filters.UpdateType.BUSINESS_MESSAGE, on_message))
    app.add_handler(CommandHandler("watch", watch_command,
                                   filters=filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE))
    app.add_handler(CallbackQueryHandler(private_only(watch_answer), pattern=r"^pw:[0-9a-f]{8}:(me|no|\d+)$"))
    app.add_handler(CallbackQueryHandler(private_only(decision), pattern=r"^pc:[ax]:[0-9a-f]{8}$"))
    app.add_handler(CallbackQueryHandler(private_only(watch_toggle), pattern=r"^pl:-?\d+$"))
