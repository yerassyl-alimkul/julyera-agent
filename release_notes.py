"""
Заметка о релизе: после деплоя бот один раз присылает всем пользователям, что изменилось (решение владельца
8 октября 2026). Текст пиши так, чтобы он был понятен любому пользователю, без технических подробностей.

Перед каждым релизом обнови RELEASE_ID (новое уникальное значение) и RELEASE_TEXT (по-русски, простыми
словами). При запуске сервиса main.py вызывает announce(): строка в release_log вставляется ДО отправки,
поэтому перезапуски и несколько экземпляров не дублируют сообщение. Пока таблицы нет (миграция 003
не выполнена), announce() ничего не делает.
"""
import logging

logger = logging.getLogger(__name__)

RELEASE_ID = "2026-12-16-ielts-studio"
RELEASE_TEXT = """🎓 JulYera подключён к платформе IELTS Studio.
Каждое занятие, которое вы ставите студенту, теперь появляется здесь отдельной задачей в категории «IELTS» — с напоминанием и в Google Calendar. Перенесли или отменили занятие — задача меняется сама.
✍️ Когда студент сдаёт эссе на проверку, приходит задача «Check writing» со сроком до его следующего занятия. Проверили — задача исчезает."""
# Кому отправить: None — всем. Иначе только владельцам (is_admin) и этим Telegram-id (решение владельца 16 декабря 2026:
# заметку про IELTS Studio — только ему и Джули).
RELEASE_AUDIENCE = {"admins": True, "telegram_ids": {1242672924}}


def _audience(users: list[dict]) -> list[dict]:
    if RELEASE_AUDIENCE is None:
        return users
    ids = RELEASE_AUDIENCE.get("telegram_ids") or set()
    return [u for u in users if (RELEASE_AUDIENCE.get("admins") and u.get("is_admin")) or u.get("telegram_user_id") in ids]


async def announce(bot, supabase, users: list[dict], reply_markup=None) -> bool:
    """Отправить заметку пользователям, если этот релиз ещё не объявлялся. True — отправлено."""
    try:
        supabase.table("release_log").insert({"id": RELEASE_ID}).execute()
    except Exception as exc:
        if getattr(exc, "code", None) != "23505" and "duplicate key" not in str(exc):
            logger.warning("Заметка о релизе не отправлена: %s", type(exc).__name__)
        return False  # уже объявлен (или таблицы ещё нет)
    sent = False
    for user in _audience(users):
        chat_id = user.get("telegram_user_id")
        if not chat_id:
            continue
        try:
            await bot.send_message(chat_id=chat_id, text=RELEASE_TEXT, reply_markup=reply_markup)
            sent = True
        except Exception as exc:
            logger.warning("Заметка о релизе не доставлена: %s", type(exc).__name__)
    return sent
