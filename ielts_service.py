"""
Платформа IELTS Studio (Julie) → задачи JulYera (и события Google Calendar).

Платформа шлёт сюда занятия и работы студентов на проверку через POST /internal/ielts/sync
(защита — секретный заголовок X-Ielts-Secret, переменная IELTS_SYNC_SECRET на Render; ключ создаёт главный
учитель в профиле платформы). Получатель — пользователь JulYera с этим Telegram-id.
ref: 'class:<uuid>' — занятие, 'review:<uuid>' — эссе на проверку. Задача находится по
tasks.source = 'ielts:<ref>' у этого пользователя. Вся логика — как у броней зала (gym_service).
"""
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

import categories_service
import google_calendar_service as gcal
import task_service
import users_service
from database import supabase
from gym_service import _find, _naive_local
from models import TaskCreate, TaskUpdate

CATEGORY = "IELTS Studio"
OLD_CATEGORY = "IELTS"  # так называлась до 16 декабря 2026: переименовываем, а не создаём вторую
CATEGORY_COLOR = "#D9C2EC"  # лавандовый, есть в палитре
SOURCE_PREFIX = "ielts:"
CLASS_PREFIX = SOURCE_PREFIX + "class:"

# Ссылка Google Meet на каждое занятие (23 декабря 2026): создаём её в событии календаря учителя и возвращаем на
# платформу функцией set_class_meet (секрет тот же, IELTS_SYNC_SECRET). Ключ ниже публичный: он есть в коде сайта.
PLATFORM_URL = "https://kxbqetseawdmkzcfrnlr.supabase.co"
PLATFORM_KEY = "sb_publishable_HwwECrLNwmq_sEJQ4xEMtg_EbkOxPyZ"
MEET_BATCH = 10  # занятий за один проход рассылки: Google ограничивает частоту создания встреч
MEET_RETRY = 30 * 60  # не получилось — следующая попытка через полчаса
_MEET = re.compile(r"^https://meet\.google\.com/")
_meet_failed: dict[str, float] = {}
_aligned: dict[str, str] = {}  # задача → ссылка, с которой уже сверена встреча события (после перезапуска сверим снова)

logger = logging.getLogger(__name__)


def _ensure_category(user_id: str) -> str:
    name = categories_service.resolve_name(user_id, CATEGORY)
    if name:
        return name
    old = categories_service._find_by_name(user_id, OLD_CATEGORY)
    if old:  # переименование переносит и задачи (rename_category)
        return categories_service.update_category(old["id"], user_id, name=CATEGORY)["name"]
    return categories_service.create_category(user_id, CATEGORY, CATEGORY_COLOR)["name"]


def _save_on_platform(class_id: str, link: str) -> Optional[str]:
    """Записывает ссылку в занятие на платформе. Возвращает ссылку, которая там теперь стоит (свою, вписанную
    учителем, платформа не меняет), или None, если не вышло или занятия уже нет."""
    try:
        res = httpx.post(f"{PLATFORM_URL}/rest/v1/rpc/set_class_meet", timeout=15, headers={"apikey": PLATFORM_KEY},
                         json={"p_secret": (os.environ.get("IELTS_SYNC_SECRET") or "").strip(),
                               "p_class": class_id, "p_url": link})
        if res.status_code == 200:
            return res.json() or None
        logger.warning("Ссылка на занятие не сохранена на платформе: HTTP %d", res.status_code)
    except Exception as exc:
        logger.warning("Ссылка на занятие не сохранена на платформе: %s", type(exc).__name__)
    return None


def ensure_link(task: dict, user_id: str) -> bool:
    """Занятие без ссылки: встреча Meet в событии календаря → ссылка на платформу → место задачи."""
    if task.get("location") or not task.get("google_event_id") or not (task.get("source") or "").startswith(CLASS_PREFIX):
        return False
    if time.monotonic() < _meet_failed.get(task["id"], 0):
        return False
    link = gcal.ensure_meet(task["google_event_id"], user_id, f"ielts-{task['id']}")
    saved = _save_on_platform(task["source"][len(CLASS_PREFIX):], link) if link else None
    if not saved:
        _meet_failed[task["id"]] = time.monotonic() + MEET_RETRY
        return False
    _meet_failed.pop(task["id"], None)
    task_service.update_task(task["id"], TaskUpdate(location=saved), user_id)
    return True


def fill_links() -> int:
    """Будущие занятия, оставшиеся без ссылки (поставлены раньше или Google не ответил), — в каждой рассылке."""
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    rows = supabase.table("tasks").select("*").like("source", CLASS_PREFIX + "%").is_("location", "null") \
        .gte("deadline", since).order("deadline").execute().data
    rows = [r for r in rows if r.get("google_event_id") and r.get("status") != "Done" and time.monotonic() >= _meet_failed.get(r["id"], 0)]
    return sum(ensure_link(r, r["user_id"]) for r in rows[:MEET_BATCH])


def align_links() -> int:
    """У студента одна ссылка на все занятия (решение владельца 23 декабря 2026, хранит платформа): встреча в событии
    календаря должна быть той же. Сверяем будущие занятия, до 10 событий за проход."""
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    rows = supabase.table("tasks").select("*").like("source", CLASS_PREFIX + "%").gte("deadline", since) \
        .order("deadline").execute().data
    rows = [r for r in rows if r.get("location") and r.get("google_event_id") and r.get("status") != "Done"
            and _aligned.get(r["id"]) != r["location"]]
    done = 0
    for r in rows[:MEET_BATCH]:
        if gcal.align_meet(r["google_event_id"], r["user_id"], r["location"]):
            _aligned[r["id"]] = r["location"]
            done += 1
    return done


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
        fields = {"task": title, "deadline": deadline, "ends_at": ends_at, "location": place}
        if not place and _MEET.match(existing.get("location") or ""):
            fields.pop("location")  # перенос занятия не стирает созданную ссылку
        task_service.update_task(existing["id"], TaskUpdate(**fields), user_id)
    else:
        task_service.create_task(TaskCreate(task=title, category=_ensure_category(user_id), source=source,
                                            deadline=deadline, ends_at=ends_at, location=place), user_id)
    if ref.startswith("class:") and not place:
        task = _find(user_id, source)
        if task:
            try:  # занятие уже сохранено: без ссылки его доберёт fill_links
                ensure_link(task, user_id)
            except Exception as exc:
                logger.warning("Ссылка на занятие не создана: %s", type(exc).__name__)
    return "updated" if existing else "created"
