"""
Проверки групповых чатов Telegram (миграция 019): личное в группе не работает, chat_id группы не запоминается,
привязка /bind, отлов задач с подтверждением, чужие и непривязанные чаты не разбираются.

    python scripts/group_chat_check.py

Только локально: база в памяти, Telegram и модель подменены.
"""
import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import isolation_check as ic  # noqa: E402

check, section = ic.check, ic.section
CHAT = -100500


def main():
    db = ic.setup_local()
    from telegram import Chat, Message, MessageEntity, Update, User
    from telegram.ext import Application

    import group_capture as g
    import groq_client
    import groups_service
    import notifier
    import telegram_handlers as h
    import users_service

    sent = []
    notifier.send_telegram = lambda chat_id, text, with_app_button=False, buttons=None: sent.append((chat_id, text)) or True
    calls = []

    def fake_detect(text, author, timezone=None):
        calls.append(text)
        return [{"task": "Почистить датасет", "deadline": "2030-01-09T23:59:00"}] if "датасет" in text else []

    groq_client.detect_group_tasks = fake_detect
    Y = users_service.create_user("Yera", 8101)
    S = users_service.create_user("Партнёр", 8102)
    X = users_service.create_user("Не в группе", 8103)
    for u in (Y, S, X):
        ic.give_categories(u, "Work")
        users_service.link_chat(u["telegram_user_id"], u["id"])
    group = groups_service.create_group(Y["id"], "Big Data")
    groups_service.join(group["invite"]["start"].split("g_")[1], S["id"])

    def upd(user, text, chat=CHAT, quoted=None, **extra):
        u = ic.tg_update(user["telegram_user_id"], text=text)
        u.effective_chat = SimpleNamespace(id=chat)
        u.message.reply_to_message = quoted
        for k, v in extra.items():
            setattr(u.message, k, v)
        return u

    def run(fn, u):
        asyncio.run(fn(u, SimpleNamespace(bot=ic.FakeBot())))
        return u

    def press(user, data, chat=CHAT):
        u = ic.tg_update(user["telegram_user_id"], callback_data=data)
        u.callback_query.message = SimpleNamespace(chat=SimpleNamespace(id=chat, type="supergroup"))
        return run(g.decision, u)

    def tasks_of(user):
        return [t for t in db.tables["tasks"] if t["user_id"] == user["id"]]

    section("Маршрутизация настоящих сообщений Telegram")
    app = Application.builder().token("1:test").build()
    h.register_handlers(app)
    bot_user = User(1, "bot", True, username="julyera_bot")
    app.bot._bot_user = bot_user

    def routed(text=None, chat_type="supergroup", **kw):
        entities = [MessageEntity("bot_command", 0, len(text.split()[0]))] if text and text.startswith("/") else []
        chat = Chat(CHAT if chat_type != "private" else 8101, chat_type)
        message = Message(1, datetime.now(timezone.utc), chat, from_user=User(8101, "Y", False), text=text,
                          entities=entities, **kw)
        message.set_bot(app.bot)
        update = Update(1, message=message)
        for handler in app.handlers[0]:
            found = handler.check_update(update)
            if found is not None and found is not False:
                return handler.callback.__module__, handler.callback.__name__
        return None

    private_only = ("start", "help", "list", "web", "categories", "spent", "income", "month", "last", "currency",
                    "today", "applepay", "digest", "remind", "split", "save", "backup")
    for kind in ("group", "supergroup"):
        leaked = [c for c in private_only if routed(f"/{c}", kind) is not None]
        check(f"{kind}: личные команды не срабатывают", not leaked, str(leaked))
    check("в группе /task → отлов группы", routed("/task x") == ("group_capture", "task_command"))
    check("в группе текст → отлов группы, не деньги и не личные задачи",
          routed("кофе 3 евро") == ("group_capture", "on_text"))
    check("в группе фото и голос игнорируются",
          routed(voice=__import__("telegram").Voice("a", "b", 1)) is None
          and routed(photo=[__import__("telegram").PhotoSize("a", "b", 1, 1)]) is None)
    check("в личке всё по-прежнему", routed("/web", "private") == ("telegram_handlers", "web_link")
          and routed("/task x", "private") == ("telegram_handlers", "task_command")
          and routed("купить хлеб", "private") == ("telegram_handlers", "handle_text"))

    section("chat_id группы")
    h._known_user(upd(Y, "x"))
    check("группа не запоминается", CHAT not in users_service.get_chat_ids(Y["id"])
          and not any(r["chat_id"] == CHAT for r in db.tables["telegram_chats"]))
    users_service.link_chat(CHAT, Y["id"])
    check("старая строка с группой в рассылки не идёт", users_service.get_chat_ids(Y["id"]) == [8101])
    wrapped_calls = []

    async def inner(u, c):
        wrapped_calls.append(1)

    u = ic.tg_update(8101, callback_data="h:web")
    u.callback_query.message = SimpleNamespace(chat=SimpleNamespace(id=CHAT, type="group"))
    run(h.private_only(inner), u)
    check("личная кнопка в группе не выполняется", not wrapped_calls)

    section("Привязка")
    msg = "я почищу датасет до среды"
    u = run(g.on_text, upd(Y, msg))
    check("до привязки тишина, в модель ничего не уходит", not u.replies and not calls)
    u = run(g.bind_command, upd(S, "/bind Big Data"))
    check("не создатель привязать не может", groups_service.by_telegram_chat(CHAT) is None)
    u = run(g.bind_command, upd(Y, "/bind"))
    check("без названия — подсказка без списка групп", "Big Data" not in u.replies[-1].text)
    u = run(g.bind_command, upd(Y, "/bind@julyera_bot big data"))
    check("создатель привязал, бот предупредил про Groq",
          groups_service.by_telegram_chat(CHAT)["id"] == group["id"] and "Groq" in u.replies[-1].text)

    section("Отлов и подтверждение")
    run(g.on_text, upd(X, msg))
    run(g.on_text, upd({"telegram_user_id": 999999}, msg))
    run(g.on_text, upd(Y, msg, chat=-777))
    run(g.on_text, upd(Y, "ок"))
    run(g.on_text, upd(Y, msg, forward_origin=object()))
    check("чужие, другой чат, короткое и пересланное — не разбираются", not calls, str(calls))
    u = run(g.on_text, upd(Y, "привет всем как дела"))
    check("обычная болтовня — бот молчит", len(calls) == 1 and not u.replies)
    before = len(db.tables["tasks"])
    u = run(g.on_text, upd(S, msg))
    data = u.replies[-1].markup.inline_keyboard[0][0].callback_data
    check("предложил, но ещё не создал", "Почистить датасет — 09.01" in u.replies[-1].text
          and len(db.tables["tasks"]) == before)
    p = press(X, data)
    check("посторонний подтвердить не может", len(db.tables["tasks"]) == before and p.answers)
    press(Y, data, chat=-777)
    check("из другого чата не подтверждается", len(db.tables["tasks"]) == before)
    sent.clear()
    p = press(Y, data)
    check("участник подтвердил — задача у обоих",
          [t["task"] for t in tasks_of(Y)] == ["Почистить датасет"] == [t["task"] for t in tasks_of(S)])
    check("уведомления только в личные чаты", sent and all(c > 0 for c, _ in sent), str(sent))
    press(Y, data)
    check("повторное нажатие без дубля", len(db.tables["tasks"]) == before + 2)
    u = run(g.on_text, upd(Y, msg))
    count = len(db.tables["tasks"])
    p = press(S, u.replies[-1].markup.inline_keyboard[0][1].callback_data)
    check("«Нет» ничего не создаёт", len(db.tables["tasks"]) == count and p.edits == ["Не добавляю."])

    section("/task, /tasks, лимит, отключение")
    quoted = SimpleNamespace(text=msg, from_user=SimpleNamespace(id=8102, is_bot=False, language_code=None))
    u = run(g.task_command, upd(Y, "/task", quoted=quoted))
    check("/task ответом на сообщение участника", u.replies and u.replies[-1].markup)
    calls.clear()
    quoted.from_user.id = 8103
    run(g.task_command, upd(Y, "/task", quoted=quoted))
    check("сообщение не участника в модель не уходит", not calls)
    u = run(g.tasks_command, upd(S, "/tasks"))
    check("/tasks — задача группы один раз", u.replies[-1].text.count("Почистить датасет") == 1, u.replies[-1].text)
    g._calls.clear()
    calls.clear()
    for _ in range(g.CALLS_PER_MINUTE + 5):
        run(g.on_text, upd(Y, "обсуждаем разные вещи"))
    check("лимит обращений к модели в минуту", len(calls) == g.CALLS_PER_MINUTE)
    run(g.unbind_command, upd(S, "/unbind"))
    check("отвязать может только создатель", groups_service.by_telegram_chat(CHAT) is not None)
    run(g.unbind_command, upd(Y, "/unbind"))
    g._calls.clear()
    calls.clear()
    run(g.on_text, upd(Y, msg))
    check("после /unbind не читает", groups_service.by_telegram_chat(CHAT) is None and not calls)

    failed = [name for ok, name in ic.results if not ok]
    print(f"\nИтого: {len(ic.results) - len(failed)} из {len(ic.results)} проверок пройдено.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
