# -*- coding: utf-8 -*-
"""
Сборка сообщений бота. Telegram понимает ограниченный HTML: b, i, u, s,
a, code, pre, blockquote. Каждая пара — отдельный blockquote, клиент рисует
его скруглённым блоком, поэтому карточка выглядит как таблица.
"""
from __future__ import annotations

import datetime as dt
import html
import re

from . import emoji as em
from . import schedule_api as api


TG_LIMIT = 4096


def esc(t) -> str:
    return html.escape(str(t or ""), quote=False)


def clamp(text: str, limit: int = TG_LIMIT) -> str:
    """
    Не даёт сообщению выйти за лимит Telegram.

    Резать вслепую нельзя: обрыв внутри тега («<blockquo») роняет разбор
    HTML, и Telegram отвечает 400 на всё сообщение целиком. Поэтому режем
    по границе блока — по последнему закрытому </blockquote>.
    """
    if len(text) <= limit:
        return text
    tail = "\n\n<i>…показано не всё, открой приложение</i>"
    cut = text[:limit - len(tail)]
    end = cut.rfind("</blockquote>")
    if end != -1:
        cut = cut[:end + len("</blockquote>")]
    else:
        nl = cut.rfind("\n")
        cut = cut[:nl] if nl > 0 else cut
    return cut + tail


def short_semestr(s: str) -> str:
    m = re.search(r"(\d{4})\s*/\s*(\d{4})", s or "")
    season = "осень" if re.search(r"осен", s or "", re.I) else \
             "весна" if re.search(r"весен", s or "", re.I) else ""
    return f"{season} {m.group(1)}/{m.group(2)[2:]}".strip() if m else (season or "")


def room_label(room: str) -> str:
    """
    «1204 м» → «ауд. 1204 м», но «Виртуальная аудитория 10» оставляем как есть:
    приписка «ауд.» к такому названию читается как масло масляное.
    """
    r = (room or "").strip()
    return f"ауд. {esc(r)}" if re.match(r"^\d", r) else esc(r)


def lesson_block(l: dict, live: bool = False, custom: bool = True) -> str:
    """
    Одна пара. Три строки, как в эталоне: номер с временем, предмет с типом,
    преподаватель с аудиторией. Тип занятия задаёт иконку — лекция, практика
    и лабораторная различаются с одного взгляда, не вчитываясь.
    """
    num = em.pair_num(l.get("pair"), custom)
    head = f"{num} <b>{esc(l['from'])}</b>–{esc(l['to'])}"
    if l.get("alt_from"):
        head += f" <i>(или {esc(l['alt_from'])})</i>"
    if live:
        head += f"  {em.ico('bell', custom)} <i>идёт сейчас</i>"

    entries = l.get("entries") or [l]

    def where(e: dict) -> str:
        tail = []
        if e.get("teacher"):
            tail.append(f"{em.ico('teacher', custom)} <i>{esc(e['teacher'])}</i>")
        if e.get("room"):
            tail.append(f"{em.ico('room', custom)} <i>{room_label(e['room'])}</i>")
        return " · ".join(tail)

    if l.get("same_subject", True):
        subject = (f"{em.kind_ico(l.get('kindCls', 'oth'), custom)} "
                   f"<b>{esc(l['subject'])}</b>")
        if l.get("kind"):
            subject += f" · {esc(l['kind']).lower()}"
        for f in l.get("flags", []):
            subject += f" <code>{esc(f)}</code>"
        # Подгруппы одного занятия идут строками под общим названием.
        lines = [head, subject] + [w for w in map(where, entries) if w]
    else:
        lines = [head]
        for e in entries:
            lines.append(f"{em.kind_ico(e.get('kindCls', 'oth'), custom)} "
                         f"<b>{esc(e['subject'])}</b>")
            w = where(e)
            if w:
                lines.append(w)

    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def human_gap(minutes: int) -> str:
    """«100» → «1 ч 40 мин»: окно человек меряет часами, а не минутами."""
    m = max(0, int(minutes or 0))
    if not m:
        return ""
    h, rest = divmod(m, 60)
    if not h:
        return f"{rest} мин"
    return f"{h} ч {rest} мин" if rest else f"{h} ч"


def gap_block(gap: dict, custom: bool = True) -> str:
    """
    Строка окна между парами.

    Своим блоком, а не примечанием к паре: окно — это то, что человек
    планирует («успею доехать?»), и искать его в хвосте предыдущей
    строки он не станет.
    """
    span = human_gap(gap.get("minutes")) or plural(
        gap.get("pairs") or 0, "пара", "пары", "пар")
    when = ""
    if gap.get("from") and gap.get("to"):
        when = "\n" + esc(gap["from"]) + " – " + esc(gap["to"])
    return (f"<blockquote>{em.ico('time', custom)} <b>Окно · {esc(span)}</b>"
            f"{when}</blockquote>")


def _now_pair(lessons: list[dict], now: dt.datetime) -> dict | None:
    mins = now.hour * 60 + now.minute
    def m(t):
        h, x = (t or "0:0").split(":")
        return int(h) * 60 + int(x)
    for l in lessons:
        if m(l["from"]) <= mins < m(l["to"]):
            return l
    return None


LUNCH_HINT = ("3-я пара — в 12:00 или 12:30: зависит от того, когда у группы "
              "обед. Укажи в /lunch, и время будет точным.")


def lunch_note(slots: list[dict]) -> str:
    """Сноска, пока группа не сказала, когда у неё обед: иначе «(или 12:30)»
    у 3-й пары остаётся загадкой."""
    if not any(s.get("alt_from") for s in slots):
        return ""
    return f"\n<i>{LUNCH_HINT}</i>"


def from_label(s: dict) -> str:
    """Начало пары; у 3-й без выбранного обеда — «12:00 (или 12:30)»."""
    return s["from"] + (f" (или {s['alt_from']})" if s.get("alt_from") else "")


def schedule_card(group: str, sched: dict, week: int, day: int, cur_week: int,
                  now: dt.datetime | None = None, custom: bool = True,
                  off: int | None = None) -> str:
    """Основная карточка расписания на конкретный день."""
    now = now or api.msk_now()
    date = api.date_for(week, day, cur_week, now.date(), off=off)
    is_today = date == now.date()

    slots = api.slots_of(sched, week, day)
    off_day = api.no_classes(date, sched.get("semestr", ""))
    live = (_now_pair(api.lessons_of(sched, week, day), now)
            if is_today and not off_day else None)

    head = f"{em.ico('calendar', custom)} <b>{api.DAY_NAMES[day]} · {api.human_date(date)}</b>"
    if is_today:
        head += " <i>· сегодня</i>"

    sub_bits = [api.week_name(week), esc(group)]
    sem = short_semestr(sched.get("semestr", ""))
    if sem:
        sub_bits.append(sem)
    sub = "<i>" + " · ".join(sub_bits) + "</i>"
    if off_day:
        sub += f"\n\n{'🎄' if date.month in (1, 12) else '📌'} <b>{esc(off_day)}</b>"

    if not slots:
        body = "\n<blockquote>☕ <b>Пар нет</b>\nМожно выдохнуть</blockquote>"
    else:
        # Окна показываем прямо между парами: студент планирует день
        # промежутками, а в списке пар окно видно только дыркой в
        # номерах, которую надо заметить самому.
        gaps = {g["after"]: g for g in api.gaps_of(slots)}
        parts = []
        for sl in slots:
            parts.append(lesson_block(
                sl,
                live is not None and any(e is live for e in sl["entries"]),
                custom))
            gap = gaps.get(sl["pair"])
            if gap:
                parts.append(gap_block(gap, custom))
        body = "\n" + "\n".join(parts)

    footer = ""
    if slots:
        # Пары считаем по слотам звонков: подгруппы — это одно занятие.
        n = len(slots)
        footer = (f"\n\n{em.ico('time', custom)} <i>{n} "
                  f"{plural(n, 'пара', 'пары', 'пар')} · "
                  f"с {slots[0]['from']} до {slots[-1]['to']}</i>")
        footer += lunch_note(slots)

    return clamp(f"{head}\n{sub}\n{body}{footer}")


def plural(n: int, one: str, few: str, many: str) -> str:
    m10, m100 = n % 10, n % 100
    if m10 == 1 and m100 != 11:
        return one
    if 2 <= m10 <= 4 and not 12 <= m100 <= 14:
        return few
    return many


def week_card(group: str, sched: dict, week: int, cur_week: int,
              custom: bool = True, off: int | None = None) -> str:
    """Свод на всю неделю. Дни с парами разворачиваются по нажатию."""
    counts = api.day_counts(sched, week)
    lines = [f"{em.ico('calendar', custom)} <b>Неделя · {api.week_name(week)}</b> · "
             f"<i>{esc(group)}</i>", ""]
    for d in range(1, 7):
        slots = api.slots_of(sched, week, d)
        date = api.date_for(week, d, cur_week, off=off)
        head = f"<b>{api.DAY_NAMES[d]}</b>, {date.strftime('%d.%m')}"
        if not slots:
            lines.append(f"<blockquote>{head} — <i>пар нет</i></blockquote>")
            continue

        def line(sl, _c=custom):
            name = (sl["subject"] if sl["same_subject"]
                    else " / ".join(e["subject"] for e in sl["entries"]))
            rooms = [room_label(e["room"]) for e in sl["entries"] if e.get("room")]
            out = (f"{em.pair_num(sl.get('pair'), _c)} "
                   f"<b>{esc(from_label(sl))}</b>–{sl['to']} {esc(name)}")
            return out + (f" · <i>{' / '.join(rooms)}</i>" if rooms else "")

        rows = "\n".join(line(sl) for sl in slots)
        off_day = api.no_classes(date, sched.get("semestr", ""))
        if off_day:
            rows = f"<b>{esc(off_day)}</b>\n{rows}"
        lines.append(
            f"<blockquote expandable>{head} — {counts[d]} "
            f"{plural(counts[d], 'пара', 'пары', 'пар')}\n{rows}</blockquote>")
    return clamp("\n".join(lines))


def no_group_text() -> str:
    return ("👋 <b>Расписание МИЭТ</b>\n\n"
            "Сначала выбери свою группу — дальше бот будет открываться сразу "
            "на сегодняшнем дне.\n\n"
            "Просто отправь название: <code>ПИН-31</code>, <code>ЭН-24</code> "
            "и так далее.")


def start_text(name: str | None = None) -> str:
    hi = f"Привет, {esc(name)}!" if name else "Привет!"
    return (f"👋 <b>{hi}</b>\n\n"
            "Я показываю расписание НИУ МИЭТ — прямо с miet.ru, всегда свежее.\n\n"
            "<blockquote>📅 Пары на любой день и неделю цикла\n"
            "🔍 Поиск по 346 группам\n"
            "📱 Мини-приложение: новости, кружки, кампус\n"
            "💬 Работает в любом чате через <code>@имя_бота</code></blockquote>\n"
            "Выбери группу — и поехали.")


OWNER = "xxxddsm"


def support_text() -> str:
    return ("<b>Поддержка</b>\n\n"
            "<blockquote>Приложение и бот сделаны студентом для студентов "
            "МИЭТ. Если что-то сломалось, показывает не то расписание или "
            "хочется новой функции — пиши, разберёмся.</blockquote>\n"
            f"Автор и поддержка: @{OWNER}\n\n"
            "<i>Бот неофициальный. Расписание и справочная информация "
            "берутся с miet.ru.</i>")


def help_text(bot_username: str = "") -> str:
    mention = f"@{bot_username}" if bot_username else "@имя_бота"
    return ("<b>Как пользоваться</b>\n\n"
            "<blockquote><b>Команды</b>\n"
            "/start — начало и выбор группы\n"
            "/today — пары на сегодня\n"
            "/tomorrow — на завтра\n"
            "/week — вся неделя\n"
            "/group — сменить группу\n"
            "/shift — поправка недели цикла\n"
            "/lunch — когда у группы обед (время 3-й пары)\n"
            "/fix — если приложение не открывается\n"
            "/support — связаться с автором</blockquote>\n"
            "<blockquote><b>В любом чате</b>\n"
            f"Напиши <code>{mention}</code> и пробел — бот предложит вставить "
            "карточку расписания. Кнопки под ней работают у всех.\n\n"
            f"<code>{mention} ПИН-31</code> — расписание конкретной группы.</blockquote>\n"
            "<blockquote><b>Неделя цикла</b>\n"
            "В МИЭТе четырёхнедельный цикл. Бот считает неделю от начала "
            "семестра. Если счёт разошёлся с деканатом — поправь через "
            "/shift, бот запомнит.</blockquote>")

def fix_text(mirror: bool, custom: bool = True) -> str:
    """
    Объяснение запасного входа — тому, у кого приложение не открылось.

    Человеку не нужен разбор маршрутизации, ему нужно понять две вещи:
    что он не сломал ничего сам и что делать сейчас. Поэтому причина
    названа одной строкой, а дальше — кнопки.
    """
    now = ("<b>запасной</b>" if mirror else "<b>обычный</b>")
    return (f"{em.ico('app', custom)} <b>Приложение не открывается?</b>\n\n"
            "Если вместо расписания видно «Не удалось загрузить» — "
            "значит до сервера не дошло соединение. Чаще всего так бывает "
            "с включённым VPN: Telegram работает через него, а наш сервер "
            "стоит в России, и путь туда из-за границы теряется.\n\n"
            "Запасной вход ведёт к тому же серверу другой дорогой — "
            "через Cloudflare. Данные, расписание и лента те же самые.\n\n"
            f"Сейчас у тебя {now} вход.")


def fix_no_mirror_text(custom: bool = True) -> str:
    """То же, но когда запасного входа ещё нет — не обещать лишнего."""
    return (f"{em.ico('app', custom)} <b>Приложение не открывается?</b>\n\n"
            "Обычно помогает одно из двух: выключить VPN и открыть снова "
            "или, наоборот, включить его и сменить страну — соединение "
            "теряется по дороге к серверу, а не у нас.\n\n"
            "<i>Если не помогло — напиши автору: /support.</i>")


def morning_off_text(custom: bool = True) -> str:
    """
    Что бот отвечает на «не присылать».

    Коротко и без уговоров: человек отказался, спорить не о чем.
    Сказать, как вернуть, всё же нужно — иначе через месяц он решит,
    что рассылка сломалась.
    """
    return (f"{em.ico('done', custom)} <b>Уведомления отключены</b>\n\n"
            "Утренние карточки с расписанием больше не придут.\n"
            "<i>Захочешь обратно — переключатель в приложении: "
            "Профиль → Утро.</i>")
