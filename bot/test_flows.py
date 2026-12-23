# -*- coding: utf-8 -*-
"""
Интеграционные проверки бота: настоящие обработчики прогоняются
синтетическими апдейтами, вместо Telegram — заглушка, которая запоминает
вызовы. Ни одного сетевого запроса: расписание подменено фикстурой.

    python -m bot.test_flows
"""
from __future__ import annotations

import datetime as dt
import os
import re
import sys
import tempfile
import time

sys.stdout.reconfigure(encoding="utf-8")
os.environ.setdefault("BOT_TOKEN", "0:TEST")
os.environ.setdefault("WEBAPP_URL", "https://example.github.io/miet-app")

# Своя база на каждый прогон — чтобы тест не трогал ни живые настройки
# людей, ни статистику. Путь переключаем ДО первого запроса: db.conn()
# запоминает соединение на поток и потом уже не переоткроет его.
from . import db                                                   # noqa: E402
db.reset_for_tests(os.path.join(tempfile.mkdtemp(), "test-users.db"))

from . import analytics                                            # noqa: E402
from . import storage                                              # noqa: E402
from . import keyboards as kbs                                     # noqa: E402
from . import main as B                                            # noqa: E402
from . import rich as rich_mod                                     # noqa: E402
from . import schedule_api as api                                  # noqa: E402
from telebot import types                                          # noqa: E402
from telebot.apihelper import ApiTelegramException                 # noqa: E402

ok = fail = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global ok, fail
    if cond:
        ok += 1
        print(f"  ✓ {name}")
    else:
        fail += 1
        print(f"  ✗ {name}  {detail}")


# ─────────────────────── фикстура расписания ───────────────────────

KIND_CLS = {"Лекция": "lek", "Практика": "pr", "Лабораторная": "lab"}


def _lesson(day, week, pair, frm, to, subj, kind, emoji, teacher, room):
    return {"day": day, "week": week, "pair": pair, "from": frm, "to": to,
            "subject": subj, "kind": kind, "kindCls": KIND_CLS.get(kind, "oth"),
            "emoji": emoji, "flags": [], "teacher": teacher, "room": room}


FIXTURE = {
    "semestr": "Осенний семестр 2026/2027",
    "times": [{"code": i, "label": f"{i} пара", "from": "09:00", "to": "10:20"}
              for i in range(1, 9)],
    "lessons": [
        _lesson(d, w, 1, "09:00", "10:20", "Базы данных", "Лекция", "📘",
                "Иванов И.И.", "1204 м")
        for d in range(1, 7) for w in range(4)
    ] + [
        _lesson(1, 0, 2, "10:30", "11:50", "Матанализ", "Практика", "✏️",
                "Петров П.П.", "3105 а"),
    ],
}

GROUPS = ["ПИН-31", "ПИН-32", "ПИН-33", "ЭН-24", "МП-11", "Аспирантура 11"]

_real_fetch_groups = api.fetch_groups
api.fetch_schedule = lambda group, force=False: FIXTURE
api.cached_schedule = lambda group: FIXTURE
api.fetch_groups = lambda force=False: GROUPS


# ─────────────────────── заглушка Telegram ───────────────────────

class FakeTelegram:
    """Запоминает вызовы вместо обращения к api.telegram.org."""

    def __init__(self):
        self.sent, self.edited, self.answers, self.inline = [], [], [], []

    def send_message(self, chat_id, text, **kw):
        self.sent.append({"chat_id": chat_id, "text": text,
                          "markup": kw.get("reply_markup")})
        return types.Message(
            message_id=len(self.sent), from_user=None, date=0,
            chat=types.Chat(chat_id, "private"), content_type="text",
            options={}, json_string="")

    def edit_message_text(self, text, **kw):
        rm = kw.get("rich_message")
        self.edited.append({"text": text, "markup": kw.get("reply_markup"),
                            "chat_id": kw.get("chat_id"),
                            "message_id": kw.get("message_id"),
                            "inline_message_id": kw.get("inline_message_id"),
                            "rich": rm.html if rm else None})

    def send_rich_message(self, chat_id, rich_message, **kw):
        self.sent.append({"chat_id": chat_id, "text": rich_message.html,
                          "rich": rich_message.html, "markup": None})
        return types.Message(
            message_id=len(self.sent), from_user=None, date=0,
            chat=types.Chat(chat_id, "private"), content_type="text",
            options={}, json_string="")

    def answer_callback_query(self, call_id, text=None, **kw):
        self.answers.append({"id": call_id, "text": text})

    def answer_inline_query(self, query_id, results, **kw):
        self.inline.append({"id": query_id, "results": results, **kw})

    def reset(self):
        self.sent.clear(); self.edited.clear()
        self.answers.clear(); self.inline.clear()


tg = FakeTelegram()
B.bot.send_message = tg.send_message
B.bot.edit_message_text = tg.edit_message_text
B.bot.answer_callback_query = tg.answer_callback_query
B.bot.answer_inline_query = tg.answer_inline_query
B.bot.send_rich_message = tg.send_rich_message
B.bot.threaded = False           # обработчики выполняются сразу, а не в пуле
B.BOT_USERNAME = "mietapp_bot"

UID, CHAT = 777001, 777001


def msg(text: str, chat_type: str = "private", chat_id: int | None = None) -> None:
    upd = types.Update.de_json({
        "update_id": 1,
        "message": {
            "message_id": 10, "date": 0,
            "chat": {"id": chat_id or CHAT, "type": chat_type},
            "from": {"id": UID, "is_bot": False, "first_name": "Дима",
                     "username": "ddos"},
            "text": text,
            "entities": ([{"type": "bot_command", "offset": 0,
                           "length": len(text.split()[0])}]
                         if text.startswith("/") else []),
        },
    })
    B.bot.process_new_updates([upd])


def press(data: str, inline: bool = False) -> None:
    payload = {
        "id": "cb1", "from": {"id": UID, "is_bot": False, "first_name": "Дима"},
        "chat_instance": "1", "data": data,
    }
    if inline:
        payload["inline_message_id"] = "INLINE123"
    else:
        payload["message"] = {
            "message_id": 10, "date": 0,
            "chat": {"id": CHAT, "type": "private"},
            "from": {"id": 1, "is_bot": True, "first_name": "bot"},
            "text": "старое", "entities": [],
        }
    B.bot.process_new_updates([types.Update.de_json(
        {"update_id": 2, "callback_query": payload})])


def inline_query(q: str) -> None:
    B.bot.process_new_updates([types.Update.de_json({
        "update_id": 3,
        "inline_query": {
            "id": "iq1", "query": q, "offset": "",
            "from": {"id": UID, "is_bot": False, "first_name": "Дима"},
        },
    })])


def edited_body(i: int = 0) -> str:
    """Текст последней правки — из rich-разметки или обычного текста."""
    e = tg.edited[i]
    return e["rich"] or e["text"] or ""


def buttons(markup) -> list[str]:
    return [b.text for row in (markup.keyboard if markup else []) for b in row]


def callbacks(markup) -> list[str]:
    return [b.callback_data for row in (markup.keyboard if markup else [])
            for b in row if b.callback_data]


# ─────────────────────────── сценарии ───────────────────────────

print("\n1. /start без группы")
tg.reset(); msg("/start")
check("приветствие одним сообщением", len(tg.sent) == 1,
      f"сообщений: {len(tg.sent)}")
hello = tg.sent[0]["text"]
check("приветствие содержит название вуза", "МИЭТ" in hello)
check("обращается по имени", "Дима" in hello)
check("список возможностей размечен", "<ul>" in hello and "<li>" in hello)
check("направления сразу в этом же сообщении",
      hello.count('data="gp|') == len(api.group_prefixes(GROUPS)),
      f"кнопок: {hello.count(chr(34) + 'gp|')}")
check("обычных эмодзи в приветствии нет",
      not re.search(r"[\U0001F300-\U0001FAFF]",
                    re.sub(r"<tg-emoji[^>]*>.*?</tg-emoji>", "", hello)),
      "нашлись эмодзи вне tg-emoji")

tg.reset(); storage.set_group(UID, "ПИН-31"); msg("/start")
check("с группой: приветствие + карточка", len(tg.sent) == 2,
      f"сообщений: {len(tg.sent)}")
check("в приветствии показана группа", "ПИН-31" in tg.sent[0]["text"])
check("есть кнопка мини-приложения", 'type="web_app"' in tg.sent[0]["text"])
check("второй — таблица расписания", "<table bordered" in tg.sent[1]["text"])
storage.set_group(UID, None)

print("\n2. Пользователь отправляет название группы")
tg.reset(); msg("пин-31")
check("группа сохранена в базе", storage.get_user(UID)["group"] == "ПИН-31",
      str(storage.get_user(UID)))
check("подтверждение + карточка", len(tg.sent) == 2, f"сообщений: {len(tg.sent)}")
card = tg.sent[1]
check("в карточке есть предмет из фикстуры", "Базы данных" in card["text"])
check("в таблице есть выравнивание по центру", 'valign="middle"' in card["text"])
check("карточка ушла таблицей", "<table bordered" in card["text"])
check("6 кнопок дней в разметке",
      card["text"].count('type="callback_data" data="D|') >= 6)
check("есть «Сегодня»", ">Сегодня</tg-button>" in card["text"])
check("есть «Отправить в чат»", ">Отправить в чат</tg-button>" in card["text"])
check("кнопка недели неактивна", 'type="disabled"' in card["text"])
check("активный день выделен цветом", 'style="primary"' in card["text"])
check("в подтверждении есть ссылка для одногруппников",
      "t.me/mietapp_bot?start=" in tg.sent[0]["text"], tg.sent[0]["text"][:120])
check("ссылка в подтверждении раскодируется обратно в группу",
      kbs.decode_group(tg.sent[0]["text"].rsplit("start=", 1)[1].strip()) == "ПИН-31")

print("\n3. Неоднозначный и пустой ввод")
tg.reset(); msg("ПИН")
check("на «ПИН» предложен выбор", len(tg.sent) == 1 and tg.sent[0]["markup"] is not None)
check("в выборе три группы ПИН", len(buttons(tg.sent[0]["markup"])) == 3,
      str(buttons(tg.sent[0]["markup"])))
tg.reset(); msg("щщщ")
check("на мусор — «не нашёл»", "не нашёл" in tg.sent[0]["text"].lower())

print("\n4. Кнопки переключения дня")
tg.reset(); press("d|2|4|ПИН-31")
check("сообщение отредактировано", len(tg.edited) == 1)
check("правка ушла по message_id", tg.edited[0]["message_id"] == 10)
check("в тексте 2-й числитель", "2-й числитель" in edited_body(), edited_body()[:80])
check("на callback ответили", len(tg.answers) == 1)

print("\n5. Кнопки во вставленном сообщении (inline)")
tg.reset(); press("d|1|2|ПИН-31", inline=True)
check("правка ушла по inline_message_id",
      tg.edited[0]["inline_message_id"] == "INLINE123")
check("chat_id не использован", tg.edited[0]["chat_id"] is None)
check("правка ушла разметкой с кнопками",
      tg.edited[0]["rich"] and "<tg-button" in tg.edited[0]["rich"])

print("\n6. Неделя, сегодня, поправка")
tg.reset(); press("w|1|ПИН-31")
body = edited_body()
check("свод недели: все шесть дней",
      all(d in body for d in ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб")))
tg.reset(); press("today|ПИН-31")
check("«Сегодня» отредактировало сообщение", len(tg.edited) == 1)
tg.reset(); press("shift|2")
check("поправка недели сохранена", storage.get_user(UID)["shift"] == 2)
storage.set_shift(UID, 0)
tg.reset(); press("noop")
check("noop ничего не ломает", len(tg.edited) == 0 and len(tg.answers) == 1)

print("\n6б. Недели листаются сдвигом, а не номером в цикле")
# Живой случай: на «2-м знаменателе» (последней неделе цикла) кнопка
# «вперёд» показывала не следующий понедельник, а начало цикла — 31 августа
# вместо 28 сентября. Даты считаем от сегодняшнего дня, чтобы проверка
# была верна в любой день.
_mon = api.monday_of(api.today())
_next = api.human_date(_mon + dt.timedelta(weeks=1))
_prev = api.human_date(_mon - dt.timedelta(weeks=1))
_far = api.human_date(_mon + dt.timedelta(weeks=5))
tg.reset(); press("D|1|1|ПИН-31")
check("«вперёд» — следующий понедельник", _next in edited_body(), (_next, edited_body()[:160]))
tg.reset(); press("D|-1|1|ПИН-31")
check("«назад» — прошлый понедельник", _prev in edited_body(), (_prev, edited_body()[:160]))
tg.reset(); press("D|5|1|ПИН-31")
check("можно уйти дальше цикла — дата честная", _far in edited_body(), (_far, edited_body()[:160]))
_cur = api.week_of_cycle(api.today(), FIXTURE["semestr"], 0)
_old = (_cur + 1) % 4                     # старая кнопка «следующая неделя цикла»
tg.reset(); press(f"d|{_old}|1|ПИН-31")
check("старая кнопка не прыгает назад", _next in edited_body(), (_next, edited_body()[:160]))
tg.reset(); press("W|1|ПИН-31")
check("свод следующей недели — с её датами",
      (_mon + dt.timedelta(weeks=1)).strftime("%d.%m") in edited_body(), edited_body()[:200])
check("стрелки свода несут сдвиг", 'data="W|0|' in edited_body() and 'data="W|2|' in edited_body(),
      edited_body()[-400:])
tg.reset(); press("D|999|1|ПИН-31")
check("безумный сдвиг обрезается, а не роняет бота", len(tg.edited) == 1, tg.edited)

print("\n6а. Обед группы: время 3-й пары 12:00 или 12:30")
_prev_group = storage.get_user(UID)["group"]
storage.set_group(UID, "ПИН-31")
FIXTURE["lessons"].append(_lesson(1, 0, 3, "12:00", "13:20", "Физика", "Лекция", "📘",
                                  "Сидоров С.С.", "3105 а"))
storage.set_lunch(UID, "ПИН-31", None)
tg.reset(); press("d|0|1|ПИН-31")
body = edited_body()
check("обед не выбран — оба времени", "12:00" in body and "12:30" in body, body[:400])
check("и подсказка про /lunch", "/lunch" in body, body[-300:])
tg.reset(); msg("/lunch")
check("/lunch отвечает", len(tg.sent) == 1, tg.sent)
check("три варианта обеда",
      callbacks(tg.sent[0]["markup"]) == ["lunch|after3", "lunch|after2", "lunch|none"],
      callbacks(tg.sent[0]["markup"]) if tg.sent else None)
tg.reset(); press("lunch|after2")
check("выбор сохранён", storage.lunch_for(UID, "ПИН-31") == "after2")
check("после выбора сообщение стало карточкой дня", len(tg.edited) == 1, tg.edited)
tg.reset(); press("d|0|1|ПИН-31")
body = edited_body() if tg.edited else ""
check("карточка сразу с 12:30–13:50", "12:30" in body and "13:50" in body, body[:400])
check("без пометки «или» и подсказки", "или 12" not in body and "/lunch" not in body, body[-300:])
tg.reset(); press("lunch|after3"); tg.reset(); press("d|0|1|ПИН-31")
body = edited_body() if tg.edited else ""
check("обед после 3-й — 12:00–13:20", "12:00" in body and "13:20" in body and "12:30" not in body, body[:400])
tg.reset(); press("lunch|none")
check("«не знаю» стирает выбор", storage.lunch_for(UID, "ПИН-31") is None)
FIXTURE["lessons"].pop()
storage.set_group(UID, _prev_group)

print("\n7. «Группа» меняется в том же чате, где нажали")
tg.reset(); press("grp", inline=True)
check("сообщение переписано на месте", len(tg.edited) == 1,
      f"правок {len(tg.edited)}, отправок {len(tg.sent)}")
check("в личку ничего не ушло", len(tg.sent) == 0)

print("\n8. Команды")
for cmd, expect in [("/today", "Базы данных"), ("/tomorrow", "Базы данных"),
                    ("/week", "неделя"), ("/help", "любом чате"),
                    ("/group", "групп")]:
    tg.reset(); msg(cmd)
    joined = " ".join(s["text"] for s in tg.sent).lower()
    check(f"{cmd} отвечает по делу", expect.lower() in joined,
          joined[:90])

print("\n9. Inline-режим")
tg.reset(); inline_query("ПИН-31")
res = tg.inline[0]["results"]
check("есть результат", len(res) >= 1)
content = res[0].input_message_content
rich_html = getattr(getattr(content, "rich_message", None), "html", None)
check("результат ушёл rich-разметкой", bool(rich_html))
check("в таблице есть расписание", "Базы данных" in rich_html)
check("кнопки внутри разметки несут группу", 'data="D|' in rich_html
      and "ПИН-31" in rich_html)
check("web_app в inline не пробрался — Telegram его там запрещает",
      'type="web_app"' not in rich_html, "web_app найден")
tg.reset(); inline_query("щщщ")
check("на мусор — пустой ответ", tg.inline[0]["results"] == [])

print("\n10. Диплинк на группу")
storage.set_group(UID, "ЭН-24")
link = kbs.share_link("mietapp_bot", "ПИН-31")
payload = link.split("start=")[1]
check(f"параметр из [A-Za-z0-9_-]: {payload}",
      all(c.isalnum() or c in "-_" for c in payload))
tg.reset(); msg(f"/start {payload}")
check("группа из ссылки применилась", storage.get_user(UID)["group"] == "ПИН-31",
      str(storage.get_user(UID)))
tg.reset(); msg("/start f0f0f0f0")
check("битый диплинк не роняет бота", len(tg.sent) >= 1)

print("\n11. Лимит длины сообщения")
from . import render                                              # noqa: E402
huge = {"semestr": "Осенний семестр 2026/2027", "times": [],
        "lessons": [_lesson(1, 0, i % 8 + 1, "09:00", "10:20",
                            "Очень длинное название предмета " * 6,
                            "Лекция", "📘", "Преподаватель И.И.", "1204 м")
                    for i in range(40)]}
big = render.schedule_card("ПИН-31", huge, 0, 1, 0)
check(f"карточка обрезана до лимита ({len(big)} символов)", len(big) <= 4096)
check("обрезано по границе блока, тег не разорван",
      big.count("<blockquote>") == big.count("</blockquote>"),
      f"{big.count('<blockquote>')} открытых, {big.count('</blockquote>')} закрытых")
check("сказано, что показано не всё", "не всё" in big)

print("\n12. Премиум-эмодзи и откат на обычные")
fancy = render.schedule_card("ПИН-31", FIXTURE, 0, 1, 0, custom=True)
plain = render.schedule_card("ПИН-31", FIXTURE, 0, 1, 0, custom=False)
check("с премиумом в разметке есть tg-emoji", "<tg-emoji emoji-id=" in fancy)
check("без премиума тега нет вовсе", "<tg-emoji" not in plain)
check("запасной эмодзи виден и без премиума", "📖" in plain and "👤" in plain)
check("каждый tg-emoji закрыт и несёт запасной внутри",
      fancy.count("<tg-emoji") == fancy.count("</tg-emoji>")
      and ">📖</tg-emoji>" in fancy)
check("структура карточки от премиума не зависит",
      plain.count("blockquote") == fancy.count("blockquote"))

B._custom_emoji["direct"] = True
calls = []


def refusing(custom):
    """Telegram отказывает в премиум-эмодзи, обычные принимает."""
    calls.append(custom)
    if custom:
        raise ApiTelegramException("sendMessage", None, {
            "error_code": 400,
            "description": "Bad Request: CUSTOM_EMOJI_INVALID"})
    return "отправлено"


res = B.with_emoji_fallback(refusing)
check("после отказа повторил обычными", calls == [True, False], str(calls))
check("результат вернулся вызывающему", res == "отправлено")
check("отказ запомнен", B._custom_emoji["direct"] is False)
calls.clear()
B.with_emoji_fallback(refusing)
check("второй раз премиум уже не пробует", calls == [False], str(calls))
B._custom_emoji["direct"] = True


def broken(custom):
    """Наша же ошибка в разметке — прятать её откатом нельзя."""
    raise ApiTelegramException("sendMessage", None, {
        "error_code": 400, "description": "Bad Request: can't parse entities"})


try:
    B.with_emoji_fallback(broken)
    check("ошибка разметки не маскируется откатом", False, "исключения не было")
except ApiTelegramException:
    check("ошибка разметки не маскируется откатом", True)
check("чужая ошибка флаг не сбрасывает", B._custom_emoji["direct"] is True)

print("\n13. Выбор группы кнопками")
tg.reset(); press("grp")
picker = edited_body()
check("шаг 1 — направления", "Выбор группы" in picker)
check("все направления кнопками",
      picker.count('data="gp|') == len(api.group_prefixes(GROUPS)),
      f"кнопок: {picker.count(chr(34) + 'gp|')}")
check("текущее направление подсвечено", 'style="primary"' in picker)

tg.reset(); press("gp|ПИН")
lst = edited_body()
check("шаг 2 — группы направления", lst.count('data="set|ПИН-') == 3,
      f"кнопок: {lst.count('set|')}")
check("есть возврат к направлениям", 'data="grp"' in lst)

# из общего чата выбор должен работать на месте, а не уводить в личку
storage.set_group(UID, "ПИН-31")
tg.reset(); press("grp", inline=True)
check("во вставленной карточке выбор работает на месте", len(tg.edited) == 1,
      f"правок: {len(tg.edited)}, сообщений в личку: {len(tg.sent)}")
check("в личку ничего не ушло", len(tg.sent) == 0)
check("правка по inline_message_id",
      tg.edited[0]["inline_message_id"] == "INLINE123")
check("есть возврат к расписанию", 'data="today|ПИН-31"' in edited_body())
tg.reset(); press("set|ПИН-33", inline=True)
check("выбор в общем чате сразу рисует расписание",
      "<table bordered" in edited_body())

tg.reset(); press("set|ПИН-32")
check("выбор сразу показывает расписание", "<table bordered" in edited_body(),
      edited_body()[:80])
check("группа сохранилась", storage.get_user(UID)["group"] == "ПИН-32")
check("подтверждение всплывашкой", "ПИН-32" in (tg.answers[0]["text"] or ""))
storage.set_group(UID, "ПИН-31")

print("\n14. Откат с rich-сообщений на обычные")
rich_html = rich_mod.day_html("ПИН-31", FIXTURE, 0, 1, 0,
                              webapp_url="https://example.org/app")
check("таблица с рамками", "<table bordered compact>" in rich_html)
check("ячейки выровнены по вертикали", 'valign="middle"' in rich_html)
check("кнопки лежат рядами", "<tg-button-row>" in rich_html)
check("у активного дня свой стиль", 'style="primary"' in rich_html)
check("номер недели некликабелен", 'type="disabled"' in rich_html)
check("кнопка приложения — web_app", 'type="web_app"' in rich_html)
check("без адреса приложения кнопки web_app нет",
      'type="web_app"' not in rich_mod.day_html("ПИН-31", FIXTURE, 0, 1, 0))
check("значения атрибутов экранированы",
      '"' not in rich_mod.esc('он сказал "да"').replace("&quot;", ""))

# сервер отказал в rich — бот обязан прислать обычную карточку
B._rich["direct"] = True


def rich_refused(chat_id, rich_message, **kw):
    raise ApiTelegramException("sendRichMessage", None, {
        "error_code": 400, "description": "Bad Request: method not found"})


B.bot.send_rich_message = rich_refused
tg.reset()
B.send_day(CHAT, "ПИН-31")
check("после отказа пришла обычная карточка", len(tg.sent) == 1,
      f"сообщений: {len(tg.sent)}")
check("это уже цитаты, а не таблица",
      "<blockquote>" in tg.sent[0]["text"] and "<table" not in tg.sent[0]["text"])
check("клавиатура вернулась под сообщение", tg.sent[0]["markup"] is not None)
check("rich больше не пробуется", B._rich["direct"] is False)
tg.reset()
B.send_day(CHAT, "ПИН-31")
check("второй раз сразу обычной", len(tg.sent) == 1
      and "<table" not in tg.sent[0]["text"])
B.bot.send_rich_message = tg.send_rich_message
B._rich["direct"] = True

print("\n15. Обрыв связи при отправке ответа")
from telebot import apihelper as _api                              # noqa: E402
check("повторы запросов включены", _api.RETRY_ON_ERROR is True)
check("попыток больше одной", _api.MAX_RETRIES > 1, str(_api.MAX_RETRIES))

# сеть падает ровно на rich-отправке — человек всё равно должен получить ответ
B._rich["direct"] = True
storage.set_group(UID, None)


def net_dead(chat_id, rich_message, **kw):
    raise ConnectionError("Connection aborted: сеть отвалилась")


B.bot.send_rich_message = net_dead
tg.reset()
msg("/start")
check("на /start всё равно пришёл ответ", len(tg.sent) >= 1,
      f"сообщений: {len(tg.sent)}")
check("ответ обычным сообщением", tg.sent and "<table" not in tg.sent[0]["text"])
check("следом предложен выбор группы",
      any("групп" in s["text"].lower() for s in tg.sent))
B.bot.send_rich_message = tg.send_rich_message
storage.set_group(UID, "ПИН-31")

print("\n16. Расписание живёт весь семестр, поправка — нет")
AUT, SPR = "Осенний семестр 2026/2027", "Весенний семестр 2026/2027"
check("цикл повторяется бесконечно, а не кончается через 4 недели",
      all(api.week_of_cycle(dt.date(2026, 9, 1) + dt.timedelta(weeks=w), AUT)
          == w % 4 for w in range(60)))
check("новый семестр начинает счёт заново",
      api.week_of_cycle(dt.date(2027, 2, 9), SPR) == 0)
check("весенний семестр стартует с февраля",
      api.semester_start(SPR) == dt.date(2027, 2, 9))

storage.set_shift(UID, 2, AUT)
check("поправка держится внутри своего семестра",
      storage.shift_for(UID, AUT) == 2)
check("в новом семестре поправка обнуляется",
      storage.shift_for(UID, SPR) == 0)
check("обнуление записано, а не только возвращено",
      storage.get_user(UID)["shift"] == 0)
storage.set_shift(UID, 0, AUT)

print("\n17. Учёт обращений и блокировка")
tg.reset(); msg("/today")
card = analytics.user_card(UID)
check("обращение записано", bool(card) and card["counts"]["commands"] > 0,
      card["counts"] if card else None)
check("профиль подтянут из Telegram",
      card["first_name"] == "Дима" and card["username"] == "ddos", card)
check("человек помечен пришедшим из бота", card["in_bot"] and not card["in_app"],
      card)

before = analytics.user_card(UID)["counts"]["commands"]
analytics.set_blocked(UID, True)
tg.reset(); msg("/today")
check("заблокированному бот молчит", not tg.sent, tg.sent)
tg.reset(); msg("/start")
check("и на /start тоже", not tg.sent, tg.sent)
tg.reset(); msg("ПИН-31")
check("и на обычный текст", not tg.sent, tg.sent)
check("но обращения всё равно считаются",
      analytics.user_card(UID)["counts"]["commands"] > before)

analytics.set_blocked(UID, False)
tg.reset(); msg("/today")
check("после разблокировки бот отвечает снова", len(tg.sent) == 1, tg.sent)


print("\n18. Пост в ленту из бота")
from . import posts as feed_mod                                    # noqa: E402
from . import publish                                              # noqa: E402

analytics.set_role(UID, "none", [], [])
tg.reset(); msg("/post")
check("без права писать бот отказывает",
      "право" in tg.sent[0]["text"], tg.sent[0]["text"][:80])
check("черновик не заведён", publish.draft_of(UID) is None)

analytics.set_role(UID, "moderator", ["posts_write"], [])
tg.reset(); msg("/post")
check("с правом бот зовёт прислать текст",
      "текст" in tg.sent[0]["text"].lower(), tg.sent[0]["text"][:80])
check("черновик заведён", publish.draft_of(UID) is not None)

tg.reset(); msg("ПИН-31")
check("текст ушёл в черновик, а не в поиск группы",
      "Черновик" in tg.sent[0]["text"], tg.sent[0]["text"][:80])
check("под черновиком есть кнопки",
      set(callbacks(tg.sent[0]["markup"])) == {"post:go", "post:anon", "post:cancel"},
      callbacks(tg.sent[0]["markup"]))

tg.reset(); press("post:go")
posts_now = feed_mod.feed(UID, "ПИН-31")["posts"]
check("пост опубликован", posts_now and posts_now[0]["text"] == "ПИН-31", posts_now[:1])
check("подписан должностью", posts_now[0]["author_label"] == "Модератор",
      posts_now[0]["author_label"])
check("черновик убран", publish.draft_of(UID) is None)

tg.reset(); msg("/post"); msg("Аноним из бота"); press("post:anon")
d = publish.draft_of(UID)
check("анонимность переключилась", d and d["anon"] is True, d)
tg.reset(); press("post:go")
check("анонимный ушёл на одобрение",
      "одобрение" in tg.edited[0]["text"], tg.edited[0]["text"][:60])
check("в ленте его нет",
      all(p["text"] != "Аноним из бота"
          for p in feed_mod.feed(UID, "ПИН-31")["posts"]))
check("но он в очереди модерации",
      any(p["text"] == "Аноним из бота" for p in feed_mod.pending(UID)))

tg.reset(); msg("/post"); msg("Передумал"); press("post:cancel")
check("отмена убирает черновик", publish.draft_of(UID) is None)
check("сообщение про отмену", "убран" in tg.edited[-1]["text"],
      tg.edited[-1]["text"][:50])

tg.reset(); msg("ПИН-31")
check("после отмены текст снова ищет группу",
      "ПИН-31" in tg.sent[0]["text"] and "Черновик" not in tg.sent[0]["text"],
      tg.sent[0]["text"][:80])
analytics.set_role(UID, "none", [], [])


print("\n19. Запасной вход в приложение")
# Кнопка меню ставится по-человечески, а не всем сразу — ловим её.
menu_set = []
B.bot.set_chat_menu_button = lambda **kw: menu_set.append(kw)

os.environ.pop("MIRROR_URL", None)
tg.reset(); msg("/fix")
check("без выложенного воркера лишнего не обещаем",
      "Cloudflare" not in tg.sent[-1]["text"], tg.sent[-1]["text"][:60])
check("но совет даём", "VPN" in tg.sent[-1]["text"], tg.sent[-1]["text"][:60])
press("entry|mirror")
check("включить нечего — предупреждаем", not storage.mirror_on(UID))

MIRROR = "https://zapas.example.workers.dev"
os.environ["MIRROR_URL"] = MIRROR
tg.reset(); msg("/fix")
check("с воркером объясняем, что это", "Cloudflare" in tg.sent[-1]["text"],
      tg.sent[-1]["text"][:60])

press("entry|mirror")
check("запасной вход включился", storage.mirror_on(UID))
check("адрес приложения стал запасным", B.app_url(UID) == MIRROR, B.app_url(UID))
check("личная кнопка меню переставлена",
      menu_set and menu_set[-1].get("chat_id") == UID,
      menu_set[-1] if menu_set else None)
check("и ведёт туда же", MIRROR in menu_set[-1]["menu_button"].web_app.url,
      menu_set[-1]["menu_button"].web_app.url)

# Самое важное: адрес меняется во ВСЕХ кнопках, а не только в этой.
tg.reset(); msg("/today")
# Карточка дня уходит либо rich-разметкой (адрес внутри html), либо
# обычным сообщением с клавиатурой — проверяем оба пути сразу.
markup = tg.sent[-1]["markup"]
links = [b.web_app.url for row in (markup.keyboard if markup else [])
         for b in row if getattr(b, "web_app", None)]
links.append(tg.sent[-1]["text"])
check("кнопка под расписанием ведёт запасным входом",
      any(MIRROR in x for x in links), tg.sent[-1]["text"][:120])
check("у соседа по чату вход остался обычным",
      B.app_url(UID + 1) == B.WEBAPP_URL, B.app_url(UID + 1))

# Зеркало умерло (13.10.2026: бот переехал, воркер смотрел на старый
# адрес). Человек ничего не нажимал — бот сам ведёт его прямо.
from bot import webapp as W
W.probe_mirror = lambda: False
menu_set.clear()
check("смерть зеркала замечена", W.check_mirror())
B.repoint_mirror_users()
check("мёртвое зеркало — адрес прямой", B.app_url(UID) == B.WEBAPP_URL, B.app_url(UID))
mine = [x for x in menu_set if x.get("chat_id") == UID]
check("личная кнопка переставлена сама",
      mine and MIRROR not in mine[-1]["menu_button"].web_app.url, menu_set)
check("владельцу тоже, даже без отметки в базе",
      any(x.get("chat_id") in B.web.admin_ids() for x in menu_set)
      or not B.web.admin_ids(), menu_set)
check("выбор человека не стёрт", storage.mirror_on(UID))
check("повтор без перемен не дёргает", not W.check_mirror())
W.probe_mirror = lambda: True
check("ожившее зеркало замечено", W.check_mirror())
check("и адрес снова запасной", B.app_url(UID) == MIRROR, B.app_url(UID))

press("entry|main")
check("возврат на обычный вход работает", not storage.mirror_on(UID))
check("и адрес вернулся", B.app_url(UID) == B.WEBAPP_URL, B.app_url(UID))

# Вход подбирается сам: приложение говорит, какая дорога не довела.
print("\n20. Вход подбирается сам")
B.web.on_entry = lambda uid: menu_set.append({"chat_id": uid, "auto": True})
user = {"id": UID, "first_name": "Т"}
me = {"blocked": False}
def entry(rep):
    menu_set.clear()
    B.web._track(user, me, {"events": [], "entry": rep})
    time.sleep(0.05)
entry({"failed": ["direct"], "works": "mirror"})
check("прямой не довёл — включён запасной", storage.mirror_on(UID))
check("и кнопка переставлена сама", menu_set and menu_set[-1]["chat_id"] == UID, menu_set)
entry({"failed": ["direct"], "works": "mirror"})
check("повтор не дёргает Telegram", not menu_set, menu_set)
entry({"failed": [], "works": "direct"})
check("без отказа ничего не меняем", storage.mirror_on(UID))
entry({"failed": ["direct", "mirror"], "works": "mirror"})
check("противоречивый отчёт не трогаем", storage.mirror_on(UID))
entry({"failed": ["mirror"], "works": "direct"})
check("зеркало не довело — обратно на обычный", not storage.mirror_on(UID))
entry("мусор")
check("мусор не роняет", not storage.mirror_on(UID))

# Старая копия приложения отчёта не шлёт — вход видно по самому запросу.
from bot import auth as A
A.check_init_data = lambda data, token: ({"id": UID}, "") if data == "ok" else (None, "signature")
menu_set.clear()
B.web.learn_route({"Origin": B.WEBAPP_URL, "CF-Worker": "x.workers.dev"}, "ok")
time.sleep(0.05)
check("страница прямая, запрос через зеркало — запасной", storage.mirror_on(UID))
check("и кнопка переставлена", menu_set and menu_set[-1]["chat_id"] == UID, menu_set)
B.web.learn_route({"Origin": MIRROR, "CF-Worker": "x.workers.dev"}, "ok")
check("страница с зеркала через зеркало — без перемен", storage.mirror_on(UID))
B.web.learn_route({"Origin": B.WEBAPP_URL}, "ok")
check("прямо и прямо — без перемен", storage.mirror_on(UID))
B.web.learn_route({"Origin": B.WEBAPP_URL, "CF-Worker": "x"}, "bad")
B.web.learn_route({"Origin": MIRROR}, "bad")
check("чужая подпись ничего не меняет", storage.mirror_on(UID))
B.web.learn_route({"Origin": MIRROR}, "ok")
check("страница с зеркала, запрос прямо — обычный", not storage.mirror_on(UID))

os.environ.pop("MIRROR_URL", None)
entry({"failed": ["direct"], "works": "mirror"})
check("без воркера запасной не включаем", not storage.mirror_on(UID))


print("\n21. Время, воскресенье и дни без пар")
import tempfile as _tf                                             # noqa: E402
from . import morning as morning_mod                               # noqa: E402
from . import news_feed as news_mod                                # noqa: E402

_utc = dt.datetime(2026, 12, 23, 22, 30, tzinfo=dt.timezone.utc)
check("в облаке UTC, а день считается московский",
      api.msk_now(_utc) == dt.datetime(2026, 12, 24, 1, 30), api.msk_now(_utc))

_real_clock = api.msk_now
storage.set_group(UID, "ПИН-31")
storage.set_shift(UID, 0, AUT)
api.msk_now = lambda utc=None: dt.datetime(2026, 12, 13, 20, 0)   # воскресенье
tg.reset(); msg("/today")
check("в воскресенье показан ближайший понедельник, а не прошедший",
      "14 декабря" in tg.sent[0]["text"], tg.sent[0]["text"][:120])
tg.reset(); msg("/tomorrow")
check("и «завтра» с ним сходится", "14 декабря" in tg.sent[0]["text"])

check("обычный день — пары есть", api.no_classes(dt.date(2026, 12, 14), AUT) == "")
check("новогодние каникулы", "каникулы" in api.no_classes(dt.date(2027, 1, 5), AUT))
check("31 декабря 2026 — перенесённый выходной",
      api.no_classes(dt.date(2026, 12, 31), AUT) != "")
check("осенняя сетка в январе уже не действует",
      "закончился" in api.no_classes(dt.date(2027, 1, 20), AUT))
check("весенняя до февраля ещё не действует",
      "не начался" in api.no_classes(dt.date(2027, 1, 20), SPR))
check("первая неделя весны — учёба", api.no_classes(dt.date(2027, 2, 8), SPR) == "")
check("23 февраля — праздник", api.no_classes(dt.date(2027, 2, 23), SPR) != "")
check("9 мая в воскресенье — выходной и понедельник",
      api.no_classes(dt.date(2027, 5, 10), SPR) != "")
check("летом весенняя сетка не действует",
      "закончился" in api.no_classes(dt.date(2027, 7, 5), SPR))
check("семестр неизвестен — не выдумываем",
      api.no_classes(dt.date(2027, 1, 20), "") == "")

api.msk_now = lambda utc=None: dt.datetime(2027, 1, 5, 9, 30)
tg.reset(); msg("/today")
check("в каникулы карточка об этом говорит",
      "каникулы" in tg.sent[0]["text"], tg.sent[0]["text"][:200])
api.msk_now = _real_clock

_real_msk = morning_mod.msk_now
morning_mod.msk_now = lambda: dt.datetime(2027, 1, 5, 7, 30)
check("в каникулы утром не будим", morning_mod.card("ПИН-31", UID) is None)
morning_mod.msk_now = lambda: dt.datetime(2026, 12, 14, 7, 30)
check("а в учебный день карточка есть", bool(morning_mod.card("ПИН-31", UID)))
morning_mod.msk_now = _real_msk

print("\n22. Чужая поломка не задевает остальных")
tg.reset(); msg("/support")
check("/support отвечает", len(tg.sent) == 1 and "xxxddsm" in tg.sent[0]["text"], tg.sent)


def blocked_by_user(chat_id, *a, **kw):
    raise ApiTelegramException("sendRichMessage", None, {
        "error_code": 403, "description": "Forbidden: bot was blocked by the user"})


B._rich["direct"] = True
B.bot.send_rich_message = blocked_by_user
tg.reset(); msg("/today")
check("один заблокировал бота — таблицы у других остались", B._rich["direct"] is True)


def telegram_down(chat_id, *a, **kw):
    raise ApiTelegramException("sendRichMessage", None, {
        "error_code": 502, "description": "Bad Gateway"})


B.bot.send_rich_message = telegram_down
tg.reset(); msg("/today")
check("Telegram споткнулся — пришла обычная карточка",
      len(tg.sent) == 1 and "<blockquote>" in tg.sent[0]["text"], tg.sent)
check("и таблицы из-за этого не отключены", B._rich["direct"] is True)
B.bot.send_rich_message = tg.send_rich_message
B._rich["direct"] = False
B._rich.since["direct"] -= 3600
check("отказ от таблиц не навсегда", B._rich["direct"] is True)

_real_sched = api.fetch_schedule


def site_down(group, force=False):
    raise RuntimeError("Расписание недоступно (503)")


api.fetch_schedule = site_down
tg.reset()
try:
    msg("/week")
    check("сайт молчит — обработчик не падает", True)
except Exception as e:                                             # noqa: BLE001
    check("сайт молчит — обработчик не падает", False, repr(e))
check("и человеку сказано об этом", len(tg.sent) == 1 and "503" not in tg.sent[0]["text"], tg.sent)
api.fetch_schedule = _real_sched

storage.set_shift(UID, 2, "Весенний семестр 2025/2026")
tg.reset(); msg("/week")
check("прошлогодняя поправка не сдвигает /week",
      api.week_name(api.week_of_cycle(api.today(), AUT)) in tg.sent[0]["text"],
      tg.sent[0]["text"][:100])

tries = []


def gone(uid, _body):
    tries.append(uid)
    raise morning_mod.Gone("bot was blocked by the user")


storage.morning_sent(UID, "")
_real_card = morning_mod.card
morning_mod.card = lambda *a, **kw: ("<b>x</b>", "x")
_day = dt.datetime(2026, 12, 14, 7, 30)
morning_mod.send_all(gone, gone, now=_day)
morning_mod.send_all(gone, gone, now=_day)
check("заблокировавшему бота утром пробуем один раз", tries.count(UID) == 1, tries)
morning_mod.card = _real_card
analytics.set_blocked(UID, True)
check("заблокированному из админки утром не пишем",
      all(r[0] != UID for r in storage.morning_list()))
analytics.set_blocked(UID, False)

api.CACHE_DIR = _tf.mkdtemp() + os.sep
api._mem["groups"] = (0, GROUPS)


class DeadSession:
    def get(self, *a, **kw):
        raise ConnectionError("miet.ru молчит")


_real_session, api._session = api._session, DeadSession()
try:
    got_groups = _real_fetch_groups()
except Exception as e:                                             # noqa: BLE001
    got_groups = repr(e)
api._session = _real_session
check("сайт молчит — список групп берётся сохранённый", got_groups == GROUPS, got_groups)

from bs4 import BeautifulSoup as _BS                               # noqa: E402
_LONG = "Учёные университета представили новую разработку на международной выставке."
_menu = "<ul><li><a href='/a'>" + "Очень длинный пункт меню про приём и образование в университете" + "</a></li></ul>"
_page = lambda inner: _BS(f"<div class='content'>{_menu}<div class='news-detail'>{inner}</div></div>",
                          "html.parser")
check("текст новости из абзацев", news_mod.text_of(_page(f"<p>{_LONG}</p>")) == _LONG)
check("и без абзацев, через переносы",
      news_mod.text_of(_page(f"{_LONG}<br><br>Вторая: {_LONG}"))
      == _LONG + "\n\nВторая: " + _LONG,
      news_mod.text_of(_page(f"{_LONG}<br><br>Вторая: {_LONG}")))
# Вёрстка miet.ru с декабря 2026, порядок блоков — с живой страницы.
_live = _BS(f"""<div class="menu"><p>{_LONG} меню</p></div>
<div class="article"><div class="article__body"><div class="article__body--section">
<h1>Заголовок новости</h1><figure><img src="/upload/a.jpg"></figure>
<p>{_LONG}</p><h3>Что сделано</h3><p>Итоги:</p><div>Первое<br>Второе</div>
<ul><li>Пункт</li></ul><blockquote>Цитата ректора</blockquote><p></p></div>
<div class="article__body--footer">Поделиться</div></div></div>""", "html.parser")
check("новая вёрстка miet.ru: весь текст статьи и ничего лишнего",
      news_mod.text_of(_live).split("\n\n") == [
          _LONG, "Что сделано", "Итоги:", "Первое", "Второе", "• Пункт", "Цитата ректора"],
      news_mod.text_of(_live))
check("меню сайта в текст не попадает",
      "меню" not in news_mod.text_of(_BS(f"<div class='content'>{_menu}<div>{_LONG}</div></div>",
                                         "html.parser")))


print("\n" + "=" * 58)
print(f"пройдено {ok}, провалено {fail}")
print("=" * 58)
sys.exit(1 if fail else 0)
