"""
Проверки отлова задач из личных переписок (миграция 020, автоматизация чатов Telegram): в саму переписку бот
ничего не пишет, без согласия по чату текст не уходит в модель, задача — только после «Добавить».

    python scripts/private_chat_check.py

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
OWNER, PARTNER, BOT = 8201, 555000, 1


def main():
    db = ic.setup_local()
    from telegram import Chat, Message, MessageEntity, Update, User, Voice
    from telegram.ext import Application

    import groq_client
    import groups_service
    import notifier
    import private_capture as p
    import telegram_handlers as h
    import users_service

    notifier.send_telegram = lambda *a, **k: True
    calls = []

    def fake_detect(text, author, timezone=None):
        calls.append((text, author))
        return [{"task": "Почистить датасет", "deadline": "2030-01-09T23:59:00"}] if "датасет" in text else []

    groq_client.detect_group_tasks = fake_detect
    Y = users_service.create_user("Yera", OWNER)
    ic.give_categories(Y, "Work")
    users_service.link_chat(OWNER, Y["id"])
    group = groups_service.create_group(Y["id"], "Big Data")

    section("Маршрутизация настоящих апдейтов")
    app = Application.builder().token("1:test").build()
    h.register_handlers(app)
    app.bot._bot_user = User(BOT, "bot", True, username="julyera_bot")

    def routed(field, text=None, **kw):
        entities = [MessageEntity("bot_command", 0, len(text.split()[0]))] if text and text.startswith("/") else []
        extra = {"business_connection_id": "c1"} if field.startswith(("business", "edited_business")) else {}
        message = Message(1, datetime.now(timezone.utc), Chat(PARTNER, "private"),
                          from_user=User(PARTNER, "P", False), text=text, entities=entities, **extra, **kw)
        message.set_bot(app.bot)
        update = Update(1, **{field: message})
        for handler in app.handlers[0]:
            found = handler.check_update(update)
            if found is not None and found is not False:
                return handler.callback.__module__, handler.callback.__name__
        return None

    from telegram.ext import CommandHandler
    commands = sorted({c for hd in app.handlers[0] if isinstance(hd, CommandHandler) for c in hd.commands})
    leaked = {c: r for c in commands if (r := routed("business_message", f"/{c} x")) and r[0] != "private_capture"}
    check("ни одна команда из переписки не выполняется", not leaked, str(leaked))
    check("все команды из переписки идут только в on_message",
          all(routed("business_message", f"/{c} x") == ("private_capture", "on_message") for c in commands))
    check("текст из переписки — только private_capture",
          routed("business_message", "кофе 3 евро") == ("private_capture", "on_message"))
    voice = routed("business_message", voice=Voice("a", "b", 1))
    check("голосовое из переписки не попадает в личные обработчики", voice == ("private_capture", "on_message"), str(voice))
    check("исправленные сообщения переписки игнорируются", routed("edited_business_message", "кофе 3 евро") is None)
    check("обычная личка с ботом работает", routed("message", "купить хлеб") == ("telegram_handlers", "handle_text")
          and routed("message", "/watch") == ("private_capture", "watch_command"))

    sent = []

    class Bot:
        id = BOT
        enabled = True

        async def send_message(self, chat_id, text, reply_markup=None, **kw):
            sent.append(SimpleNamespace(chat_id=chat_id, text=text, markup=reply_markup, extra=kw))

        async def get_business_connection(self, connection_id):
            owner = {"c1": OWNER, "stranger": 424242}[connection_id]
            return SimpleNamespace(user=SimpleNamespace(id=owner), is_enabled=self.enabled)

    bot = Bot()
    context = SimpleNamespace(bot=bot)

    def msg(text, sender=PARTNER, connection="c1", chat=PARTNER, **kw):
        in_chat = []

        async def reply_text(*a, **k):
            in_chat.append(a)

        m = SimpleNamespace(text=text, business_connection_id=connection, via_bot=None, sender_business_bot=None,
                            forward_origin=None, reply_text=reply_text,
                            chat=SimpleNamespace(id=chat, type="private", first_name="Партнёр", last_name=None),
                            from_user=SimpleNamespace(id=sender, is_bot=False))
        for k, v in kw.items():
            setattr(m, k, v)
        asyncio.run(p.on_message(SimpleNamespace(business_message=m), context))
        assert not in_chat, "бот написал в переписку"

    def press(fn, data, tg=OWNER):
        u = ic.tg_update(tg, callback_data=data)
        markups = []

        async def edit_markup(reply_markup=None):
            markups.append(reply_markup)

        u.callback_query.edit_message_reply_markup = edit_markup
        u.markups = markups
        asyncio.run(fn(u, context))
        return u

    def tasks():
        return [t for t in db.tables.get("tasks", []) if t["user_id"] == Y["id"]]

    section("Согласие по чату")
    text = "я почищу датасет до среды"
    msg(text, connection="stranger")
    check("подключение не одобренного человека — тишина", not sent and not calls)
    msg(text)
    check("новый чат: вопрос только владельцу, в модель ничего",
          len(sent) == 1 and sent[0].chat_id == OWNER and "Партнёр" in sent[0].text and not calls
          and text not in sent[0].text)
    msg(text)
    check("повторно не спрашивает", len(sent) == 1)
    buttons = [row[0] for row in sent[0].markup.inline_keyboard]
    token = buttons[0].callback_data.split(":")[1]
    press(p.watch_answer, f"pw:{token}:me", tg=999)
    check("чужой не может дать согласие", not db.tables.get("private_watch"))
    press(p.watch_answer, f"pw:{token}:0")
    check("согласие сохранено вместе с группой",
          db.tables["private_watch"][0]["enabled"] and db.tables["private_watch"][0]["group_id"] == group["id"])

    section("Отлов")
    sent.clear()
    msg("привет, как у тебя дела")
    check("болтовня — бот молчит", len(calls) == 1 and not sent)
    calls.clear()
    msg("/web дай ссылку пожалуйста")
    msg("ок")
    msg(text, forward_origin=object())
    msg(text, sender_business_bot=object())
    msg(text, chat=BOT)
    msg(text, chat=OWNER)
    check("команды, короткое, пересланное, чат с ботом и «Избранное» не разбираются", not calls, str(calls))
    msg(text, sender=OWNER)
    check("автор своего сообщения — владелец", calls[-1][1] == "Yera")
    check("предложение уходит только в чат владельца с ботом, без business_connection_id",
          len(sent) == 1 and sent[0].chat_id == OWNER and not sent[0].extra and not tasks())
    data = sent[0].markup.inline_keyboard[0][0].callback_data
    press(p.decision, data, tg=999)
    check("чужой не подтверждает", not tasks())
    u = press(p.decision, data)
    check("«Добавить» — задача в выбранной группе", [t["task"] for t in tasks()] == ["Почистить датасет"]
          and tasks()[0]["group_id"] == group["id"], str(u.edits))
    press(p.decision, data)
    check("без дубля", len(tasks()) == 1)

    section("/watch и отключение")
    u = ic.tg_update(OWNER, text="/watch")
    asyncio.run(p.watch_command(u, context))
    toggle = u.replies[-1].markup.inline_keyboard[0][0]
    check("/watch показывает чат включённым", toggle.text == "✅ Партнёр")
    t = press(p.watch_toggle, toggle.callback_data)
    calls.clear()
    msg(text)
    check("выключили — в модель ничего", not db.tables["private_watch"][0]["enabled"] and not calls
          and t.markups[-1].inline_keyboard[0][0].text.startswith("⬜️"))
    press(p.watch_toggle, toggle.callback_data)
    sent.clear()
    msg(text)
    data = sent[-1].markup.inline_keyboard[0][0].callback_data
    press(p.decision, data.replace(":a:", ":x:"))
    check("«Нет» ничего не создаёт", len(tasks()) == 1)
    calls.clear()
    bot.enabled = False
    p._connections.clear()
    msg(text)
    check("подключение отключено — не читает", not calls)
    bot.enabled = True
    p._connections.clear()
    users_service.set_blocked(Y["id"], True) if hasattr(users_service, "set_blocked") else \
        db.tables["users"][0].update(blocked=True)
    msg(text)
    check("отключённый пользователь — не читает", not calls)

    failed = [name for ok, name in ic.results if not ok]
    print(f"\nИтого: {len(ic.results) - len(failed)} из {len(ic.results)} проверок пройдено.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
