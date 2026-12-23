"""
Проверки автоматических ссылок Google Meet у занятий IELTS Studio (ielts_service.ensure_link / fill_links).

    python scripts/ielts_meet_check.py

Только локально: база в памяти, Google Calendar и платформа подменены.
"""
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import calendar_check as cc  # noqa: E402
import isolation_check as ic  # noqa: E402

check, section = ic.check, ic.section


def main():
    db = ic.setup_local()
    os.environ["IELTS_SYNC_SECRET"] = "s" * 40
    from fastapi.testclient import TestClient
    import google_calendar_service as gcal
    import ielts_service
    import main as app_main
    import users_service

    client = TestClient(app_main.app, raise_server_exceptions=False)
    user = users_service.create_user("Учитель", 4001)
    ic.give_categories(user, "Общее")
    db.tables["google_credentials"] = [{"user_id": user["id"], "access_token": "t", "refresh_token": "r",
                                        "token_expiry": "2030-01-01T00:00:00+00:00", "needs_reconnect": False}]
    state = {"google": True, "platform": 200, "n": 0, "requests": []}

    class Calendar(cc.FakeCalendar):
        def patch(self, calendarId, eventId, body, sendUpdates=None, conferenceDataVersion=0):
            def run():
                if not state["google"]:
                    raise cc._http_error(403)
                assert conferenceDataVersion == 1
                conf = body["conferenceData"]
                if conf is None:
                    self.events[eventId].pop("hangoutLink", None)
                    return dict(self.events[eventId])
                if "conferenceId" in conf:
                    if state.get("reject"):
                        raise cc._http_error(400)
                    self.events[eventId]["hangoutLink"] = conf["entryPoints"][0]["uri"]
                    return dict(self.events[eventId])
                state["requests"].append(body["conferenceData"]["createRequest"]["requestId"])
                state["n"] += 1
                self.events[eventId]["hangoutLink"] = f"https://meet.google.com/aaa-bbbb-{state['n']:03d}"
                return dict(self.events[eventId])
            return SimpleNamespace(execute=run)

        def update(self, calendarId, eventId, body):  # Google без conferenceDataVersion встречу сохраняет
            link = self.events[eventId].get("hangoutLink")
            res = super().update(calendarId, eventId, body)

            def run():
                out = res.execute()
                if link:
                    self.events[eventId]["hangoutLink"] = link
                return out
            return SimpleNamespace(execute=run)

    account = cc.FakeAccount()
    cal = account.cals["primary"] = Calendar()
    gcal.build = lambda *_, credentials=None, **__: account
    gcal._refresh = lambda creds: None
    platform, own = {}, {}

    def fake_post(url, json=None, headers=None, timeout=None):
        assert url.endswith("/rpc/set_class_meet") and json["p_secret"] == "s" * 40
        if state["platform"] != 200:
            return SimpleNamespace(status_code=state["platform"], json=lambda: None)
        platform[json["p_class"]] = own.get(json["p_class"]) or json["p_url"]
        return SimpleNamespace(status_code=200, json=lambda: platform[json["p_class"]])
    ielts_service.httpx = SimpleNamespace(post=fake_post)

    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)

    def send(ref, action="upsert", place=None, shift=0):
        s = start + timedelta(hours=shift)
        return client.post("/internal/ielts/sync", headers={"X-Ielts-Secret": "s" * 40}, json={
            "telegram_id": 4001, "action": action, "ref": ref, "title": "IELTS Speaking", "place": place,
            "start": s.isoformat(), "end": (s + timedelta(hours=1)).isoformat()}).json().get("result")

    def task(ref):
        return next(t for t in db.tables["tasks"] if t["source"] == "ielts:" + ref)

    section("Новое занятие")
    check("занятие создано", send("class:1") == "created")
    link = task("class:1").get("location")
    event = cal.events[task("class:1")["google_event_id"]]
    check("ссылка в задаче, событии и на платформе", link and event["location"] == link == event["hangoutLink"] == platform["1"])
    send("class:2")
    check("у другого занятия своя ссылка", platform["2"] != platform["1"])

    section("Правки")
    check("перенос не меняет ссылку", send("class:1", shift=5) == "updated" and task("class:1")["location"] == link)
    check("и событие", cal.events[task("class:1")["google_event_id"]]["location"] == link and state["n"] == 2)
    check("эхо платформы новую не создаёт", send("class:1", place=link) == "updated" and state["n"] == 2)
    send("class:3", place="https://zoom.us/j/1")
    check("своя ссылка учителя остаётся", task("class:3")["location"] == "https://zoom.us/j/1" and state["n"] == 2)
    send("review:9")
    check("проверке эссе ссылка не нужна", not task("review:9").get("location") and state["n"] == 2)
    check("удаление", send("class:2", "remove") == "removed")

    section("Сбои и старые занятия")
    state["google"] = False
    check("Google отказал — занятие всё равно создано", send("class:4") == "created" and not task("class:4").get("location"))
    check("календарь не просит переподключения", not db.tables["google_credentials"][0]["needs_reconnect"])
    state["google"] = True
    check("сразу не повторяем", ielts_service.fill_links() == 0)
    ielts_service._meet_failed.clear()
    check("потом ссылка появляется", ielts_service.fill_links() == 1 and platform["4"] == task("class:4")["location"])
    state["platform"] = 404
    send("class:5")
    made = state["n"]
    check("платформа не ответила — задача ждёт", not task("class:5").get("location"))
    state["platform"] = 200
    ielts_service._meet_failed.clear()
    check("повтор берёт ту же встречу", ielts_service.fill_links() == 1 and state["n"] == made)
    own["6"] = "https://zoom.us/j/6"
    send("class:6")
    check("ссылку, вписанную на платформе, не затираем", task("class:6")["location"] == "https://zoom.us/j/6")
    state["platform"] = 404
    for i in range(20, 35):
        send(f"class:{i}")
    state["platform"] = 200
    ielts_service._meet_failed.clear()
    check("пачками по 10", [ielts_service.fill_links() for _ in range(3)] == [10, 5, 0])

    section("Одна ссылка на студента")
    for n in range(5):
        ielts_service.align_links()
    room = "https://meet.google.com/roo-mmmm-one"
    ev = lambda ref: cal.events[task(ref)["google_event_id"]]
    for ref in ("class:1", "class:4"):
        send(ref, place=room)
    check("ссылка сменилась — встреча события пока старая", ev("class:1")["hangoutLink"] != room == ev("class:1")["location"])
    check("сверка ставит общую комнату", ielts_service.align_links() == 2 and
          ev("class:1")["hangoutLink"] == ev("class:4")["hangoutLink"] == room)
    check("второй раз не трогаем", ielts_service.align_links() == 0)
    send("class:5", place="https://zoom.us/j/5")
    ielts_service.align_links()
    check("у Zoom лишней встречи нет", "hangoutLink" not in ev("class:5"))
    state["reject"] = True
    send("class:20", place=room)
    check("Google не принял комнату — чужая встреча убрана", ielts_service.align_links() == 1
          and "hangoutLink" not in ev("class:20") and ev("class:20")["location"] == room)
    state["reject"], state["google"] = False, False
    send("class:21", place=room)
    check("сбой — попробуем снова", ielts_service.align_links() == 0)
    state["google"] = True
    check("и получилось", ielts_service.align_links() == 1 and ev("class:21")["hangoutLink"] == room)

    failed = [name for ok, name in ic.results if not ok]
    print(f"\nИтого: {len(ic.results) - len(failed)} из {len(ic.results)} проверок пройдено.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
