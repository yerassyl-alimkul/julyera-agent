"""
Платформа IELTS Studio (Julie) → задачи JulYera (и события Google Calendar).

Платформа шлёт сюда занятия и работы студентов на проверку через POST /internal/ielts/sync
(защита — секретный заголовок X-Ielts-Secret, переменная IELTS_SYNC_SECRET на Render; ключ создаёт главный
учитель в профиле платформы). Получатель — пользователь JulYera с этим Telegram-id.
ref: 'class:<uuid>' — занятие, 'review:<uuid>' — эссе на проверку. Задача находится по
tasks.source = 'ielts:<ref>' у этого пользователя. Вся логика — как у броней зала (gym_service).
"""
from datetime import datetime
from typing import Optional

import categories_service
import task_service
import users_service
from gym_service import _find, _naive_local
from models import TaskCreate, TaskUpdate

CATEGORY = "IELTS Studio"
OLD_CATEGORY = "IELTS"  # так называлась до 16 декабря 2026: переименовываем, а не создаём вторую
CATEGORY_COLOR = "#D9C2EC"  # лавандовый, есть в палитре
SOURCE_PREFIX = "ielts:"


def _ensure_category(user_id: str) -> str:
    name = categories_service.resolve_name(user_id, CATEGORY)
    if name:
        return name
    old = categories_service._find_by_name(user_id, OLD_CATEGORY)
    if old:  # переименование переносит и задачи (rename_category)
        return categories_service.update_category(old["id"], user_id, name=CATEGORY)["name"]
    return categories_service.create_category(user_id, CATEGORY, CATEGORY_COLOR)["name"]


def sync(telegram_id: int, action: str, ref: str, title: Optional[str] = None, start: Optional[datetime] = None,
         end: Optional[datetime] = None, place: Optional[str] = None) -> str:
    """Возвращает: no_user | blocked | created | updated | removed | skipped."""
    user = users_service.get_by_telegram_id(telegram_id)
    if not user:
        return "no_user"
    if user.get("blocked"):
        return "blocked"
    user_id = user["id"]
    source = SOURCE_PREFIX + ref
    existing = _find(user_id, source)

    if action == "remove":
        if existing:
            task_service.delete_task(existing["id"], user_id, quiet=True)
            return "removed"
        return "skipped"

    if not (title and start and end):
        return "skipped"
    deadline, ends_at = _naive_local(start, user_id), _naive_local(end, user_id)
    if existing:
        task_service.update_task(existing["id"], TaskUpdate(task=title, deadline=deadline, ends_at=ends_at,
                                                            location=place), user_id)
        return "updated"
    task_service.create_task(TaskCreate(task=title, category=_ensure_category(user_id), source=source,
                                        deadline=deadline, ends_at=ends_at, location=place), user_id)
    return "created"
