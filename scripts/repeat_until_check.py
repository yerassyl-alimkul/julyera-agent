"""
Проверки миграции 021: «Повторять до» у повторяющихся задач (серия событий в Google Calendar с правилом
RRULE до даты окончания, конец серии при закрытии последнего повтора, вопрос «до какого числа» в боте)
и свои эмодзи у категорий (в названии события календаря).

    python scripts/repeat_until_check.py

Только локально: настоящий main.py и сервисы, база в памяти, Google и Groq подменены. Код выхода 1,
если хоть одна проверка не прошла.
"""
import asyncio
import os
import sys
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import isolation_check as ic  # noqa: E402
from calendar_check import FakeAccount  # noqa: E402

check, section = ic.check, ic.section


def main():
    db = ic.setup_local()
    from fastapi.testclient import TestClient

    import calendar_sync
    import google_calendar_service as gcal
    import groq_client
    import main as app_main
    import task_service
    import telegram_handlers as h
    import users_service

    client = TestClient(app_main.app, raise_server_exceptions=False)
    A = users_service.create_user("Повторы A", 5001)
    B = users_service.create_user("Повторы B", 5002)
    ic.give_categories(A, "Work", "Учёба")
    ic.give_categories(B, "Work")
    for u in (A, B):
        users_service.link_chat(u["telegram_user_id"], u["id"])
    hA, hB = ic.key_headers(A), ic.key_headers(B)
    db.tables["google_credentials"] = [{"user_id": A["id"], "access_token": "tok-A", "refresh_token": "r",
                                        "token_expiry": "2030-01-01T00:00:00+00:00", "needs_reconnect": False}]
    account = FakeAccount()
    cal = account.cals["primary"]
    gcal.build = lambda *_, credentials=None, **__: account
    gcal._refresh = lambda creds: None
    rule = gcal.recurrence_rule
    tz = "Europe/Rome"

    def task_of(task_id):
        return next(t for t in db.tables["tasks"] if t["id"] == task_id)

    section("Правило повтора для Google Calendar")
    base = {"deadline": "2030-01-07T09:00:00", "status": "To Do"}
    check("по будням", rule({**base, "recurrence_pattern": "weekdays"}, tz) == "RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR")
    check("каждый день", rule({**base, "recurrence_pattern": "daily"}, tz) == "RRULE:FREQ=DAILY")
    check("по дням недели (пн, ср)", rule({**base, "recurrence_pattern": "days", "recurrence_days": [0, 2]}, tz)
          == "RRULE:FREQ=WEEKLY;BYDAY=MO,WE")
    check("каждый месяц 15-го", rule({**base, "recurrence_pattern": "monthly", "recurrence_days": [15]}, tz)
          == "RRULE:FREQ=MONTHLY;BYMONTHDAY=15")
    check("31-е — последний день короткого месяца",
          rule({**base, "recurrence_pattern": "monthly", "recurrence_days": [31]}, tz)
          == "RRULE:FREQ=MONTHLY;BYMONTHDAY=28,29,30,31;BYSETPOS=-1")
    check("каждый год — в том же месяце", rule({**base, "recurrence_pattern": "yearly"}, tz)
          == "RRULE:FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=7")
    winter = rule({**base, "recurrence_pattern": "weekdays", "recurrence_until": "2030-01-31"}, tz)
    check("до даты — конец того дня по часам пользователя (UTC)", winter.endswith(";UNTIL=20300131T225959Z"), winter)
    check("без повтора и у закрытой задачи правила нет",
          rule(base, tz) is None and rule({**base, "recurrence_pattern": "daily", "status": "Done"}, tz) is None)
    check("последний повтор перенесли за дату окончания — разовое событие",
          rule({**base, "recurrence_pattern": "daily", "recurrence_until": "2030-01-05"}, tz) is None)

    section("«Повторять до» в приложении")
    r = client.post("/tasks", headers=hA, json={"task": "Daily", "category": "Work", "deadline": "2030-01-07T06:00:00",
                                                "recurrence_pattern": "weekdays", "recurrence_until": "2030-01-10"})
    daily = r.json()
    check("задача сохраняется с датой окончания", r.status_code == 201 and daily["recurrence_until"] == "2030-01-10", r.text[:200])
    ev = cal.events.get(daily["google_event_id"])
    check("в календаре — одна серия событий по будням до 10 января",
          ev and ev["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;UNTIL=20300110T225959Z"], str(ev and ev.get("recurrence")))
    r = client.post("/tasks", headers=hA, json={"task": "Рано", "category": "Work", "deadline": "2030-01-07T06:00:00",
                                                "recurrence_pattern": "daily", "recurrence_until": "2030-01-01"})
    check("дата окончания раньше задачи → 422", r.status_code == 422)
    r = client.post("/tasks", headers=hA, json={"task": "Разовая", "category": "Work", "deadline": "2030-01-07T06:00:00",
                                                "recurrence_until": "2030-02-01"})
    check("у задачи без повтора дата окончания не сохраняется", r.status_code == 201 and not r.json().get("recurrence_until"))
    r = client.patch(f"/tasks/{daily['id']}", headers=hB, json={"recurrence_until": "2031-01-01"})
    check("чужую задачу не изменить (404)", r.status_code == 404)

    section("Закрыли повтор")
    days = []
    current = daily
    for _ in range(5):
        client.patch(f"/tasks/{current['id']}", headers=hA, json={"status": "Done"})
        done = task_of(current["id"])
        nxt = [t for t in db.tables["tasks"] if t["task"] == "Daily" and t["status"] != "Done"]
        days.append(current["deadline"][:10])
        if not nxt:
            break
        current = nxt[0]
    check("серия идёт по будням и заканчивается на дате окончания",
          days == ["2030-01-07", "2030-01-08", "2030-01-09", "2030-01-10"], str(days))
    check("после последнего повтора новых задач нет",
          not [t for t in db.tables["tasks"] if t["task"] == "Daily" and t["status"] != "Done"])
    check("закрытая задача больше не повторяется (вернули из архива — дубля не будет)",
          done["is_recurring"] is False and done["recurrence_pattern"] is None)
    jy = [e for e in cal.events.values() if (e.get("summary") or "").endswith("Daily")]
    check("в календаре не осталось открытых серий Daily", all(e["status"] == "cancelled" for e in jy), str(len(jy)))
    first = task_of(daily["id"])
    client.patch(f"/tasks/{daily['id']}", headers=hA, json={"status": "Done"})
    check("повторная галочка ничего не дублирует",
          len([t for t in db.tables["tasks"] if t["task"] == "Daily"]) == 4 and first["status"] == "Done")

    r = client.post("/tasks", headers=hA, json={"task": "Спорт", "category": "Work", "deadline": "2030-01-07T18:00:00",
                                                "recurrence_pattern": "daily"})
    sport = r.json()
    r = client.patch(f"/tasks/{sport['id']}", headers=hA, json={"recurrence_until": "2030-03-01"})
    check("дату окончания можно поставить потом", r.json()["recurrence_until"] == "2030-03-01")
    check("…и серия в календаре обновилась",
          cal.events[sport["google_event_id"]]["recurrence"][0].endswith("UNTIL=20300301T225959Z"))
    r = client.patch(f"/tasks/{sport['id']}", headers=hA, json={"recurrence_pattern": None})
    check("сняли повтор — дата окончания тоже снята, событие разовое",
          r.json()["recurrence_until"] is None and "recurrence" not in cal.events[sport["google_event_id"]])

    section("Синхронизация из календаря не трогает свою серию")
    r = client.post("/tasks", headers=hA, json={"task": "Сериал", "category": "Work",
                                                "deadline": (datetime.now(ZoneInfo(tz)) + timedelta(days=1)).strftime("%Y-%m-%dT10:00:00"),
                                                "recurrence_pattern": "daily"})
    serial = r.json()
    sid = serial["google_event_id"]
    start = datetime.fromisoformat(serial["deadline"]).replace(tzinfo=ZoneInfo(tz))
    for k in range(3):  # Google отдаёт повторения серии по отдельности (singleEvents)
        day = start + timedelta(days=k)
        cal.add(f"{sid}_{day:%Y%m%dT%H%M%SZ}", "💼 Сериал", {"dateTime": day.isoformat()},
                {"dateTime": (day + timedelta(minutes=30)).isoformat()}, recurringEventId=sid,
                extendedProperties={"private": {"julyera": "1"}})
    before = len(db.tables["tasks"])
    calendar_sync.sync_user(A["id"])
    check("повторения своей серии не становятся задачами", len(db.tables["tasks"]) == before)
    check("задача серии на месте", task_of(serial["id"])["status"] == "To Do")

    section("Эмодзи категорий")
    cats = {c["name"]: c for c in client.get("/categories", headers=hA).json()}
    check("старое поведение: у Work — 💼, пока эмодзи не задан", gcal.category_emoji(A["id"], "Work") == "💼")
    r = client.patch(f"/categories/{cats['Учёба']['id']}", headers=hA, json={"emoji": "🎓"})
    check("свой эмодзи сохраняется", r.status_code == 200 and r.json()["emoji"] == "🎓", r.text[:200])
    for bad in ("ab", "1", "🎓 x"):
        r = client.patch(f"/categories/{cats['Учёба']['id']}", headers=hA, json={"emoji": bad})
        check(f"не эмодзи «{bad}» → 422", r.status_code == 422)
    r = client.patch(f"/categories/{cats['Work']['id']}", headers=hA, json={"emoji": "👨‍💻"})
    check("составной эмодзи (👨‍💻) — можно", r.status_code == 200 and r.json()["emoji"] == "👨‍💻")
    r = client.patch(f"/categories/{cats['Work']['id']}", headers=hB, json={"emoji": "🔥"})
    check("чужую категорию не изменить", r.status_code == 404)
    r = client.post("/tasks", headers=hA, json={"task": "Экзамен", "category": "Учёба", "deadline": "2030-02-01T09:00:00"})
    exam = r.json()
    check("в календаре событие с эмодзи категории", cal.events[exam["google_event_id"]]["summary"] == "🎓 Экзамен")
    check("и у задач Work — новый эмодзи после смены",
          cal.events[serial["google_event_id"]]["summary"] == "👨‍💻 Сериал",
          cal.events[serial["google_event_id"]]["summary"])
    r = client.patch(f"/categories/{cats['Учёба']['id']}", headers=hA, json={"emoji": ""})
    check("эмодзи можно убрать", r.json()["emoji"] is None)
    check("…и из названия события тоже", cal.events[exam["google_event_id"]]["summary"] == "Экзамен")
    r = client.post("/categories", headers=hA, json={"name": "Спорт", "color": "#A9C89D", "emoji": "🏋️"})
    check("новая категория сразу с эмодзи", r.status_code == 201 and r.json()["emoji"] == "🏋️", r.text[:200])
    cal.edit(exam["google_event_id"], summary="🏋️ Экзамен")  # кто-то вставил эмодзи вручную — оставляем
    calendar_sync.sync_user(A["id"])
    check("правка названия в Google по-прежнему приходит в задачу", task_of(exam["id"])["task"] == "🏋️ Экзамен")

    section("Бот: вопрос «до какого числа»")
    task_service.parse_text_to_tasks = lambda *a, **k: [{"task": "Daily AgencyOS", "category": "Work",
                                                        "deadline": "2030-03-04T06:00:00", "priority": "Mid",
                                                        "is_recurring": True, "recurrence_pattern": "weekdays"}]
    replies = []

    class Msg:
        async def reply_text(self, text, reply_markup=None, **_):
            replies.append((text, reply_markup))
    update = SimpleNamespace(effective_user=SimpleNamespace(id=5001, language_code="ru", first_name="A"),
                             effective_chat=SimpleNamespace(id=5001, type="private"), message=Msg())
    asyncio.run(h._record_tasks(update, A, "по будням в 7 утра daily agencyos"))
    asked = [r for r in replies if r[1] and any("ru:" in (b.callback_data or "") for row in r[1].inline_keyboard for b in row)]
    check("после повторяющейся задачи бот спрашивает, до какого числа", len(asked) == 1, str([r[0] for r in replies]))
    created = next(t for t in db.tables["tasks"] if t["task"] == "Daily AgencyOS")
    edited = []

    async def answer(*a, **k):
        return None

    async def edit(text, **k):
        edited.append(text)
    q = SimpleNamespace(data=f"ru:1m:{created['id']}", answer=answer, edit_message_text=edit,
                        from_user=SimpleNamespace(id=5001, language_code="ru"))
    asyncio.run(h.repeat_until_callback(SimpleNamespace(callback_query=q, effective_user=q.from_user), None))
    check("«1 месяц» — до дня перед тем же числом следующего месяца",
          str(task_of(created["id"])["recurrence_until"]) == "2030-04-03" and "03.04.2030" in edited[-1], str(edited))
    qB = SimpleNamespace(data=f"ru:no:{created['id']}", answer=answer, edit_message_text=edit,
                         from_user=SimpleNamespace(id=5002, language_code="ru"))
    asyncio.run(h.repeat_until_callback(SimpleNamespace(callback_query=qB, effective_user=qB.from_user), None))
    check("чужая кнопка ничего не меняет", str(task_of(created["id"])["recurrence_until"]) == "2030-04-03")
    check("«2 недели» и «до конца года»", h._until_for("2w", date(2030, 3, 4)) == date(2030, 3, 17)
          and h._until_for("y", date(2030, 3, 4)) == date(2030, 12, 31))
    check("«1 месяц» от 31 января — до 27 февраля", h._until_for("1m", date(2030, 1, 31)) == date(2030, 2, 27))

    failed = [name for ok, name in ic.results if not ok]
    print(f"\nИтого: {len(ic.results) - len(failed)} из {len(ic.results)} проверок пройдено.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
