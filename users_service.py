"""
Пользователи сервиса (владелец и допущенные им люди) и привязка Telegram-чатов к ним.

Backend работает с ключом service_role, который обходит защиту в базе, поэтому изоляция данных
держится только на условии user_id в каждом запросе к tasks, notes, subtasks, telegram_chats,
google_credentials. user_id всегда берётся из проверенного входа, клиент его не присылает.
"""
import logging
from typing import Optional

from database import supabase

logger = logging.getLogger(__name__)

TABLE = "users"
CHATS_TABLE = "telegram_chats"


def get_by_id(user_id: str) -> Optional[dict]:
    result = supabase.table(TABLE).select("*").eq("id", user_id).execute()
    return result.data[0] if result.data else None


def get_by_telegram_id(telegram_user_id: int) -> Optional[dict]:
    result = supabase.table(TABLE).select("*").eq("telegram_user_id", int(telegram_user_id)).execute()
    return result.data[0] if result.data else None


def get_by_access_key(access_key: str) -> Optional[dict]:
    if not access_key:
        return None
    result = supabase.table(TABLE).select("*").eq("access_key", access_key).execute()
    return result.data[0] if result.data else None


def create_user(name: str, telegram_user_id: int) -> dict:
    """Создаёт пользователя. Если человек с таким Telegram-id уже есть, возвращает его (без дубля)."""
    existing = get_by_telegram_id(telegram_user_id)
    if existing:
        return existing
    result = supabase.table(TABLE).insert(
        {"name": name or f"Пользователь {telegram_user_id}", "telegram_user_id": int(telegram_user_id)}
    ).execute()
    if not result.data:
        raise RuntimeError("Не удалось создать пользователя")
    return result.data[0]


def list_users(include_blocked: bool = False) -> list[dict]:
    """Пользователи — для рассылок и групп. Отключённых владельцем (blocked, migration 016) — только для админа."""
    rows = supabase.table(TABLE).select("*").execute().data
    return rows if include_blocked else [u for u in rows if not u.get("blocked")]


def set_language(user_id: str, language: str) -> bool:
    """Язык интерфейса и бота (ru | en | kk, миграция 017). Без колонки в базе — молча False."""
    try:
        supabase.table(TABLE).update({"language": language}).eq("id", user_id).execute()
        return True
    except Exception as exc:
        logger.warning("Язык пользователя не сохранён: %s", type(exc).__name__)
        return False


def set_blocked(user_id: str, blocked: bool) -> None:
    supabase.table(TABLE).update({"blocked": bool(blocked)}).eq("id", user_id).execute()


def list_admins() -> list[dict]:
    return [u for u in list_users() if u.get("is_admin")]


def is_admin(user: Optional[dict]) -> bool:
    return bool(user and user.get("is_admin"))


def link_chat(chat_id: int, user_id: str) -> None:
    """Запоминает чат пользователя, чтобы слать туда напоминания."""
    supabase.table(CHATS_TABLE).upsert({"chat_id": int(chat_id), "user_id": user_id}).execute()


def get_chat_ids(user_id: str) -> list[int]:
    result = supabase.table(CHATS_TABLE).select("chat_id").eq("user_id", user_id).execute()
    # Только личные чаты: у групп и каналов chat_id отрицательный. Личные сводки, напоминания и копии туда не идут,
    # даже если такая строка уже осталась в таблице.
    return [row["chat_id"] for row in result.data if int(row["chat_id"]) > 0]


DEFAULT_TIMEZONE = "Europe/Rome"


def timezone_of(user_id: str) -> str:
    """Часовой пояс пользователя (users.timezone) для событий календаря и разбора «сегодня/завтра».
    Неизвестное или пустое значение — пояс по умолчанию."""
    from zoneinfo import ZoneInfo

    user = get_by_id(user_id)
    name = (user or {}).get("timezone") or DEFAULT_TIMEZONE
    try:
        ZoneInfo(name)
    except Exception:
        return DEFAULT_TIMEZONE
    return name


def set_calendar_import(user_id: str, enabled: bool) -> None:
    """Выключатель «Переносить события из Google Calendar в задачи» (users.calendar_import, миграция 007)."""
    supabase.table(TABLE).update({"calendar_import": bool(enabled)}).eq("id", user_id).execute()


def calendar_import_enabled(user_id: str) -> bool:
    user = get_by_id(user_id)
    return bool(user) and user.get("calendar_import") is not False
