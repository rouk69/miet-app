# -*- coding: utf-8 -*-
"""
Клиент расписания МИЭТ. Порт js/schedule.js — логика недель и разбора
предметов должна совпадать с мини-приложением, иначе бот и веб-версия
покажут разные пары.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import threading
import time
from typing import Any

import requests

from . import paths

log = logging.getLogger("miet.schedule")

API = "https://miet.ru/schedule/data"
GROUPS_API = "https://miet.ru/schedule/groups"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
TTL = 6 * 60 * 60          # расписание меняется редко, но не «никогда»

# Имя кеша с номером: в записях прибавились поля, которые рисует
# приложение (короткое имя преподавателя, группа), и старые файлы под
# тем же именем отдавали бы расписание без них — на диске Amvera они
# переживают выкладку.
GROUPS_TTL = 24 * 60 * 60

# Версия формата разобранного расписания. Меняется, когда в записи пары
# появляются новые поля: старые файлы кеша тогда просто перестают находиться,
# а не отдают наружу записи без нужных ключей.
CACHE_VERSION = 2

CACHE_DIR = paths.path(".cache") + os.sep
os.makedirs(CACHE_DIR, exist_ok=True)

DAY_NAMES = ["", "Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота"]
DAY_SHORT = ["", "Пн", "Вт", "Ср", "Чт", "Пт", "Сб"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря"]

_session = requests.Session()
_session.headers.update({"User-Agent": UA})
# Пул соединений под многопоточный опрос: иначе requests держит по 10 на хост
# и потоки начинают ждать друг друга на ровном месте.
_session.mount("https://", requests.adapters.HTTPAdapter(
    pool_connections=4, pool_maxsize=20, max_retries=2))

_mem: dict[str, tuple[float, Any]] = {}

# Замок на каждую группу отдельно, а не один общий: общий сериализовал бы
# все запросы и при десятке пользователей они вставали бы в очередь. Здесь
# же параллельные запросы разных групп идут одновременно, а одинаковые —
# ждут первого и берут готовый результат из кеша.
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


# ─────────────────────────── кеш ───────────────────────────

def _cache_path(key: str) -> str:
    safe = re.sub(r"[^0-9A-Za-zА-Яа-яёЁ_-]", "_", key)
    return os.path.join(CACHE_DIR, f"v{CACHE_VERSION}_{safe}.json")


def _cache_get(key: str, ttl: int | None):
    """
    Сохранённое расписание. `ttl=None` — «любой давности».

    Без срока копия нужна ровно в одном случае: сайт института не
    ответил. Расписание меняется раз в семестр, поэтому вчерашнее — это
    то же самое расписание, а «недоступно» человеку, который спросил про
    ближайшую пару, не помогает ничем.
    """
    hit = _mem.get(key)
    if hit and (ttl is None or time.time() - hit[0] < ttl):
        return hit[1]
    p = _cache_path(key)
    if os.path.exists(p) and (ttl is None
                              or time.time() - os.path.getmtime(p) < ttl):
        try:
            data = json.load(open(p, encoding="utf-8"))
            _mem[key] = (os.path.getmtime(p), data)
            return data
        except (json.JSONDecodeError, OSError):
            pass
    return None


def _cache_put(key: str, data) -> None:
    _mem[key] = (time.time(), data)
    try:
        # Через временный файл: перезапуск посреди записи оставлял бы
        # обрезанную копию — ту самую, что нужна, когда сайт молчит.
        path = _cache_path(key)
        tmp = f"{path}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass       # кеш не критичен, работаем и без него


# ─────────────────────── даты и недели ───────────────────────

def msk_now(utc: dt.datetime | None = None) -> dt.datetime:
    """
    Московское время без пометки пояса.

    Контейнер в облаке живёт по UTC, и date.today() там до трёх ночи —
    вчера: человек, проверявший после полуночи завтрашние пары, получал
    ушедший день, а отметка «идёт сейчас» отставала на три часа.
    """
    utc = utc or dt.datetime.now(dt.timezone.utc)
    return utc.replace(tzinfo=None) + dt.timedelta(hours=3)


def today() -> dt.date:
    """Сегодня в Москве. dt.date.today() в боте не использовать."""
    return msk_now().date()


def monday_of(d: dt.date) -> dt.date:
    """Понедельник недели, в которую попадает дата (воскресенье — к прошедшей)."""
    return d - dt.timedelta(days=d.weekday())


def semester_start(semestr: str) -> dt.date:
    """Осенний семестр считаем с 1 сентября, весенний — с 9 февраля."""
    m = re.search(r"(\d{4})\s*/\s*(\d{4})", semestr or "")
    autumn = bool(re.search(r"осен", semestr or "", re.I))
    if not m:
        now = today()
        return (dt.date(now.year, 9, 1) if autumn or now.month >= 8
                else dt.date(now.year, 2, 9))
    return dt.date(int(m.group(1)), 9, 1) if autumn else dt.date(int(m.group(2)), 2, 9)


# Недели цикла так, как их зовёт официальное расписание miet.ru (weekText
# в его сборке). Порт WEEK_NAMES из js/schedule.js — держать одинаковыми.
WEEK_NAMES = ("1-й числитель", "1-й знаменатель", "2-й числитель", "2-й знаменатель")


def week_name(week: int) -> str:
    return WEEK_NAMES[week % 4]


def week_of_cycle(d: dt.date, semestr: str, shift: int = 0) -> int:
    """Номер недели в четырёхнедельном цикле МИЭТ, 0..3."""
    start = monday_of(semester_start(semestr))
    weeks = (monday_of(d) - start).days // 7
    return (weeks + shift) % 4


# Нерабочие праздничные дни (ст. 112 ТК) — одинаковые каждый год.
HOLIDAYS = {**{(1, d): "Новогодние каникулы" for d in range(1, 9)},
            (2, 23): "День защитника Отечества",
            (3, 8): "Международный женский день",
            (5, 1): "Праздник Весны и Труда",
            (5, 9): "День Победы",
            (6, 12): "День России",
            (11, 4): "День народного единства"}

# Выходные, перенесённые постановлением правительства: их не вычислить.
MOVED_DAYS_OFF = {dt.date(2026, 12, 31): "Новогодние каникулы"}


def no_classes(d: dt.date, semestr: str) -> str:
    """
    Почему в этот день пар нет, хотя сетка их показывает. Пусто — учёба.

    miet.ru отдаёт четырёхнедельную сетку без дат: первого января и в
    разгар сессии она та же, что в октябре, и бот честно присылал бы в
    7:30 «первая пара в 9:00». Точных сроков сессии сайт не сообщает,
    поэтому границы взяты с запасом: осенняя сетка кончается с годом,
    весенняя — с июнем. Порт noClasses из js/schedule.js — держать
    одинаковыми, check_app сверяет их по дням.
    """
    name = HOLIDAYS.get((d.month, d.day)) or MOVED_DAYS_OFF.get(d)
    if not name and d.isoweekday() == 1:
        # Праздник выпал на воскресенье — выходной переезжает на понедельник.
        eve = d - dt.timedelta(days=1)
        name = HOLIDAYS.get((eve.month, eve.day)) if eve.month != 1 else None
    if name:
        return f"{name} — пар обычно нет"

    if not re.search(r"\d{4}\s*/\s*\d{4}", semestr or ""):
        return ""                      # семестр неизвестен — не выдумываем
    start = semester_start(semestr)
    end = dt.date(start.year + 1, 1, 1) if start.month == 9 else dt.date(start.year, 7, 1)
    if d < monday_of(start):
        return "Семестр ещё не начался"
    if d >= end:
        return "Семестр закончился — экзамены смотри на miet.ru"
    return ""


def human_date(d: dt.date) -> str:
    return f"{d.day} {MONTHS_GEN[d.month - 1]}"


# ─────────────────────── разбор предмета ───────────────────────

KIND_MAP = {"лек": ("Лекция", "📘", "lek"),
            "пр": ("Практика", "✏️", "pr"),
            "лаб": ("Лабораторная", "🔬", "lab")}


def parse_subject(raw: str) -> dict:
    """«[ФТД] [ДСТ] Быстрые алгоритмы [Лек]» → части."""
    name = (raw or "").strip()
    flags: list[str] = []

    def grab(m):
        flags.append(m.group(1).upper())
        return ""

    name = re.sub(r"\[(ФТД|ДСТ|ФАК)\]", grab, name, flags=re.I)
    kind = ""
    m = re.search(r"\[([^\]]+)\]\s*$", name)
    if m:
        kind = m.group(1).strip()
        name = name[:m.start()]
    name = re.sub(r"\s{2,}", " ", name).strip()

    low = kind.lower()
    label, emoji, cls = kind, "📗", "oth"
    for pref, (lbl, emo, code) in KIND_MAP.items():
        if low.startswith(pref):
            label, emoji, cls = lbl, emo, code
            break
    # cls повторяет kindCls из js/schedule.js: по нему и веб, и бот выбирают
    # оформление типа занятия, и коды обязаны совпадать.
    return {"name": name, "kind": label, "emoji": emoji, "cls": cls,
            "flags": flags}


_hhmm = lambda s: (re.search(r"T(\d{2}:\d{2})", s or "") or [None, ""])[1] \
    if re.search(r"T(\d{2}:\d{2})", s or "") else ""


def _time_of(iso: str) -> str:
    m = re.search(r"T(\d{2}:\d{2})", iso or "")
    return m.group(1) if m else ""


# ─────────────────────── запросы к API ───────────────────────

def fetch_groups(force: bool = False) -> list[str]:
    if not force:
        hit = _cache_get("groups", GROUPS_TTL)
        if hit:
            return hit
    try:
        r = _session.get(GROUPS_API, timeout=25)
        r.encoding = "utf-8"
        if r.status_code != 200:
            raise RuntimeError(f"Список групп недоступен ({r.status_code})")
        groups = r.json()
        # Заглушка сайта вместо списка не должна затереть хороший кеш.
        if not isinstance(groups, list) or not groups:
            raise RuntimeError("Список групп пришёл пустым")
    except Exception as e:                              # noqa: BLE001
        # Как и у расписания: вчерашний список лучше, чем «недоступно».
        old_copy = _cache_get("groups", ttl=None)
        if old_copy:
            log.info("miet.ru молчит (%s) — список групп сохранённый", e)
            return old_copy
        raise
    _cache_put("groups", groups)
    return groups


def _normalize(js: dict) -> dict:
    times = [{"code": t.get("Code"), "label": t.get("Time"),
              "from": _time_of(t.get("TimeFrom")), "to": _time_of(t.get("TimeTo"))}
             for t in js.get("Times", [])]
    lessons = []
    for d in js.get("Data", []):
        cls = d.get("Class") or {}
        s = parse_subject(cls.get("Name"))
        lessons.append({
            "day": d.get("Day"),                     # 1..6 — Пн..Сб
            "week": d.get("DayNumber"),              # 0..3 — неделя цикла
            "pair": (d.get("Time") or {}).get("Code"),
            "from": _time_of((d.get("Time") or {}).get("TimeFrom")),
            "to": _time_of((d.get("Time") or {}).get("TimeTo")),
            "subject": s["name"],
            "kind": s["kind"],
            "kindCls": s["cls"],
            "emoji": s["emoji"],
            "flags": s["flags"],
            # Полное имя показывает бот, короткое — приложение: в
            # карточке «сейчас идёт» на длинное просто нет места.
            "teacher": cls.get("Teacher") or cls.get("TeacherFull") or "",
            "teacherShort": cls.get("Teacher") or "",
            "room": (d.get("Room") or {}).get("Name") or "",
            "group": (d.get("Group") or {}).get("Name") or "",
        })
    lessons.sort(key=lambda x: (x["day"] or 0, x["pair"] or 0))
    return {"semestr": js.get("Semestr", ""), "times": times, "lessons": lessons}


# Сколько ещё живёт просроченная копия, пока обновление идёт в фоне.
# Шесть часов — это «расписание за сегодня», сутки — «оно же, но вчера
# скачанное»: и то и другое одно и то же расписание, а вот ожидание в
# полторы секунды человек замечает каждый раз.
STALE_TTL = 24 * 60 * 60

# Группы, за которыми уже пошли в фон: второй такой же поход не нужен.
_refreshing: set[str] = set()


def _refresh_later(group: str) -> None:
    """Обновляет копию в фоне, ничего не сообщая наружу."""
    key = f"sched2_{group}"
    if key in _refreshing:
        return
    _refreshing.add(key)

    def work():
        try:
            fetch_schedule(group, force=True)
        except Exception as e:                          # noqa: BLE001
            log.info("фоновое обновление %s не вышло: %s", group, e)
        finally:
            _refreshing.discard(key)

    threading.Thread(target=work, name=f"sched-{group}", daemon=True).start()


def fetch_schedule(group: str, force: bool = False) -> dict:
    """
    Расписание группы: из памяти, из файла или из сети.

    Свежую копию отдаём сразу. Просроченную, но не старее суток, —
    тоже сразу, а обновление уходит в фон: расписание меняется раз в
    семестр, и заставлять человека ждать полторы секунды сетевого
    запроса ради тех же самых пар незачем. В сеть он ждёт только тогда,
    когда показать действительно нечего.
    """
    key = f"sched2_{group}"
    if not force:
        hit = _cache_get(key, TTL)
        if hit:
            return hit
        warm = _cache_get(key, STALE_TTL)
        if warm:
            _refresh_later(group)
            return warm
    with _lock_for(key):
        # Пока ждали замок, соседний поток мог уже всё скачать.
        if not force:
            hit = _cache_get(key, TTL)
            if hit:
                return hit
        try:
            r = _session.get(API, params={"group": group}, timeout=20)
            r.encoding = "utf-8"
            if r.status_code != 200:
                raise RuntimeError(f"Расписание недоступно ({r.status_code})")
            data = _normalize(r.json())
        except Exception as e:                          # noqa: BLE001
            # Сайт института падает и чинится сам, а расписание меняется
            # раз в семестр: отдать вчерашнюю копию честнее, чем сказать
            # «недоступно» человеку, который спросил, где ему быть через
            # десять минут.
            old_copy = _cache_get(key, ttl=None)
            if old_copy:
                log.info("miet.ru молчит (%s) — отдаю сохранённое", e)
                return old_copy
            raise
        _cache_put(key, data)
    return data


def warm_up(groups: list[str]) -> threading.Thread:
    """
    Тянет расписание перечисленных групп в фоне.

    После перезапуска контейнера кеш пуст, и первый вопрос каждого
    человека упирается в сеть — а перезапуск случается на каждой
    выкладке. Прогрев занимает секунды и снимает эту заминку с тех
    групп, которые спрашивают чаще всего.
    """
    def work():
        time.sleep(10)
        done = 0
        for group in groups:
            try:
                fetch_schedule(group)
                done += 1
            except Exception as e:                      # noqa: BLE001
                log.info("прогрев %s не вышел: %s", group, e)
            time.sleep(0.3)
        if done:
            log.info("расписание прогрето для %d групп", done)

    t = threading.Thread(target=work, name="sched-warmup", daemon=True)
    t.start()
    return t


def cached_schedule(group: str) -> dict | None:
    """Отдаёт расписание, только если оно уже в кеше. Нужно inline-режиму:
    там на ответ есть секунды, и лезть в сеть за каждым кандидатом нельзя."""
    return _cache_get(f"sched2_{group}", TTL)


# Обед в МИЭТ — 40 минут: после 2-й пары (11:50) или после 3-й (13:20),
# см. privet-miet.ru/faq. Значит, 3-я пара 12:00–13:20 или 12:30–13:50, а
# 4-я всегда с 14:00. Сайт МИЭТ пишет всем 12:00 и не говорит, у кого какой
# обед, — выбирает человек. Порт withLunch из js/schedule.js: держать
# одинаковыми.
LUNCH_THIRD = {"after3": ("12:00", "13:20"), "after2": ("12:30", "13:50")}


def with_lunch(sched: dict, lunch: str | None) -> dict:
    """Копия расписания со временем 3-й пары по обеду группы.

    Обед не выбран — время сайта и пометка `alt_from` («или 12:30»).
    Правим только то, что пришло во времени сайта: чужое не трогаем.
    """
    if not isinstance(sched, dict) or not isinstance(sched.get("lessons"), list):
        return sched
    t = LUNCH_THIRD.get(lunch or "")

    def fix(l: dict) -> dict:
        if l.get("pair") != 3 or l.get("from") != "12:00":
            return l
        return {**l, "from": t[0], "to": t[1]} if t else {**l, "alt_from": "12:30"}

    times = [({**x, "from": t[0], "to": t[1]}
              if t and x.get("code") == 3 and x.get("from") == "12:00" else x)
             for x in sched.get("times") or []]
    return {**sched, "lessons": [fix(l) for l in sched["lessons"]], "times": times,
            "lunch": lunch if t else None}


def lessons_of(sched: dict, week: int, day: int) -> list[dict]:
    return [l for l in sched.get("lessons", [])
            if l["week"] == week and l["day"] == day]


def slots_of(sched: dict, week: int, day: int) -> list[dict]:
    """
    Пары дня — по одной записи на слот звонков.

    В одном слоте у группы может стоять несколько занятий сразу: язык или
    физкультура делятся на подгруппы, и МИЭТ отдаёт их отдельными записями
    с одним и тем же временем. Если считать записи парами, у П-13 в
    понедельник выходит «7 пар» вместо шести, а две подгруппы английского
    выглядят как пятая и шестая пара с одинаковым временем.

    Поэтому записи одного слота собираются вместе: время и номер пары
    общие, а преподаватели с аудиториями идут списком внутри.
    """
    out: list[dict] = []
    by_pair: dict[int, dict] = {}
    for l in lessons_of(sched, week, day):
        slot = by_pair.get(l["pair"])
        if slot is None:
            slot = {"pair": l["pair"], "from": l["from"], "to": l["to"],
                    "alt_from": l.get("alt_from"), "entries": []}
            by_pair[l["pair"]] = slot
            out.append(slot)
        slot["entries"].append(l)

    for slot in out:
        first = slot["entries"][0]
        names = {e["subject"] for e in slot["entries"]}
        # Обычно подгруппы — это один предмет у разных преподавателей.
        # Если предметы всё же разные, показывать общий заголовок нельзя.
        slot["same_subject"] = len(names) == 1
        slot["subject"] = first["subject"] if slot["same_subject"] else ""
        slot["kind"] = first["kind"] if slot["same_subject"] else ""
        slot["kindCls"] = first["kindCls"] if slot["same_subject"] else "oth"
        slot["emoji"] = first["emoji"] if slot["same_subject"] else "📗"
        slot["flags"] = first["flags"] if slot["same_subject"] else []
        slot["split"] = len(slot["entries"]) > 1
    out.sort(key=lambda s: s["pair"] or 0)
    return out


def gaps_of(slots: list[dict]) -> list[dict]:
    """
    Окна между парами: где в дне пропущен слот звонков.

    Студент планирует день не пáрами, а промежутками: «после второй у
    меня окно до четвёртой» — это полтора часа, за которые успеваешь
    доехать, поесть или доделать лабу. В расписании они видны только
    дыркой в номерах пар, и её приходилось замечать самому, сверяя
    время окончания одной строки с началом следующей.

    Возвращает список: между какими парами окно, сколько слотов оно
    занимает и с какого по какое время идёт.
    """
    out = []
    for before, after in zip(slots, slots[1:]):
        a = before.get("pair") or 0
        b = after.get("pair") or 0
        missed = b - a - 1
        if missed <= 0:
            continue
        out.append({
            "after": a,          # после какой пары
            "before": b,         # и до какой
            "pairs": missed,     # сколько пар пропущено
            "from": before.get("to") or "",
            "to": after.get("from") or "",
            "minutes": _minutes_between(before.get("to"), after.get("from")),
        })
    return out


def _minutes_between(start: str, end: str) -> int:
    """Сколько минут между «14:20» и «15:50». Не разобрали — ноль."""
    def mins(t):
        m = re.match(r"^(\d{1,2}):(\d{2})$", str(t or ""))
        return int(m.group(1)) * 60 + int(m.group(2)) if m else None
    a, b = mins(start), mins(end)
    return b - a if a is not None and b is not None and b > a else 0


def day_counts(sched: dict, week: int) -> list[int]:
    """Сколько пар в каждый день недели — считаем слоты, а не записи."""
    seen: list[set] = [set() for _ in range(7)]
    for l in sched.get("lessons", []):
        if l["week"] == week and 1 <= (l["day"] or 0) <= 6:
            seen[l["day"]].add(l["pair"])
    return [len(s) for s in seen]


def resolve_group(query: str, groups: list[str]) -> list[str]:
    """Ищет группу по неточному вводу: регистр и пробелы не важны."""
    q = re.sub(r"\s+", "", (query or "").lower()).replace("ё", "е")
    if not q:
        return []
    exact = [g for g in groups
             if re.sub(r"\s+", "", g.lower()).replace("ё", "е") == q]
    if exact:
        return exact
    return [g for g in groups
            if q in re.sub(r"\s+", "", g.lower()).replace("ё", "е")]


def date_for(week: int, day: int, cur_week: int, now: dt.date | None = None,
             off: int | None = None) -> dt.date:
    """
    Календарная дата для дня выбранной недели.

    `off` — сдвиг в неделях от текущей (+1 — следующая, −1 — прошлая).
    Без него дата считалась разностью НОМЕРОВ в цикле, и после
    «2-го знаменателя» (3) следующая неделя цикла (0) уезжала на три недели
    НАЗАД: вместо 28 сентября бот показывал 31 августа. Номер в цикле
    повторяется каждые четыре недели, а сдвиг — нет.
    """
    now = now or today()
    if off is None:
        off = week - cur_week
    mon = monday_of(now) + dt.timedelta(weeks=off)
    return mon + dt.timedelta(days=day - 1)


# Насколько далеко листать: семестр — это ~20 недель, дальше смысла нет,
# а в callback_data число не должно расти без предела.
OFF_MIN, OFF_MAX = -26, 26


def clamp_off(off: int) -> int:
    return max(OFF_MIN, min(OFF_MAX, int(off)))


def ahead_off(week: int, cur_week: int) -> int:
    """Ближайшая впереди неделя с этим номером цикла: 0..3 недели вперёд.
    Нужна для кнопок старого формата, где лежал номер, а не сдвиг."""
    return (week - cur_week) % 4


def group_prefix(g: str) -> str:
    """Буквенная часть названия: «ПИН-31» → «ПИН», «Аспирантура 11» → «Аспирантура»."""
    m = re.match(r"^([А-Яа-яЁёA-Za-z]+)", (g or "").strip())
    return m.group(1) if m else (g or "")[:3]


def group_prefixes(groups: list[str]) -> list[str]:
    """Направления по алфавиту: в сетке из трёх десятков кнопок предсказуемый
    порядок ищется глазами быстрее, чем порядок по популярности."""
    return sorted({group_prefix(g) for g in groups}, key=lambda s: s.lower())


def groups_with_prefix(groups: list[str], prefix: str) -> list[str]:
    return [g for g in groups if group_prefix(g) == prefix]
