# -*- coding: utf-8 -*-
"""
Настройки пользователей: группа и поправка недели.
SQLite, а не JSON-файл: бот отвечает в нескольких потоках, и одновременная
перезапись файла рано или поздно съела бы чужие записи.

Схема и соединение переехали в db.py: та же таблица users хранит теперь и
профиль человека для админки, а два места, где она создаётся, однажды
разошлись бы в разные схемы.
"""
from __future__ import annotations

import logging

from .db import conn

log = logging.getLogger("miet.storage")


def get_user(user_id: int) -> dict:
    row = conn().execute(
        "SELECT group_name, week_shift, shift_semestr FROM users WHERE user_id=?",
        (user_id,)).fetchone()
    if not row:
        return {"group": None, "shift": 0, "shift_semestr": None}
    return {"group": row[0], "shift": row[1] or 0, "shift_semestr": row[2]}


def shift_for(user_id: int, semestr: str) -> int:
    """
    Поправка недели, если она настраивалась для этого же семестра.

    Цикл в новом семестре начинается заново, и сдвиг, выставленный осенью,
    весной почти наверняка окажется другим. Молча применять старый нельзя —
    человек увидел бы не ту неделю и не понял почему. Поэтому при смене
    семестра поправка обнуляется.
    """
    u = get_user(user_id)
    if not u["shift"]:
        return 0
    if semestr and u["shift_semestr"] and u["shift_semestr"] != semestr:
        set_shift(user_id, 0, semestr)
        return 0
    return u["shift"]


def set_group(user_id: int, group: str, username: str | None = None) -> None:
    c = conn()
    # NULLIF: мини-приложение знает ник не всегда, и пустая строка оттуда не
    # должна стирать ник, добытый ботом.
    c.execute("""INSERT INTO users (user_id, group_name, username, updated_at)
                 VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                 ON CONFLICT(user_id) DO UPDATE SET
                   group_name=excluded.group_name,
                   username=COALESCE(NULLIF(excluded.username, ''), users.username),
                   updated_at=CURRENT_TIMESTAMP""",
              (user_id, group, username))
    c.commit()
    # Выбор группы — это и есть момент, когда пришедший по чужой ссылке
    # начал пользоваться приложением. До него приглашение висит в
    # ожидании: переход, после которого человек сразу ушёл, очка не
    # приносит. Сбой учёта не должен помешать сохранить группу — за этим
    # он и завёрнут: расписание важнее розыгрыша.
    try:
        from .raffle import settle
        settle(user_id)
    except Exception:                                       # noqa: BLE001
        log.exception("не удалось зачесть приглашение для %s", user_id)


def set_shift(user_id: int, shift: int, semestr: str | None = None) -> None:
    c = conn()
    c.execute("""INSERT INTO users (user_id, week_shift, shift_semestr, updated_at)
                 VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                 ON CONFLICT(user_id) DO UPDATE SET
                   week_shift=excluded.week_shift,
                   shift_semestr=excluded.shift_semestr,
                   updated_at=CURRENT_TIMESTAMP""",
              (user_id, shift % 4, semestr))
    c.commit()


def stats() -> dict:
    c = conn()
    total = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    with_group = c.execute(
        "SELECT COUNT(*) FROM users WHERE group_name IS NOT NULL").fetchone()[0]
    return {"users": total, "with_group": with_group}

def popular_groups(limit: int = 15) -> list[str]:
    """
    Группы, которые спрашивают чаще других.

    Нужны для прогрева: после перезапуска контейнера кеш расписания
    пуст, и первый же человек ждёт полторы секунды сетевого запроса.
    Пятнадцати групп хватает: у бота их несколько сотен, но обращаются
    в основном к своим.
    """
    rows = conn().execute(
        "SELECT group_name, COUNT(*) AS n FROM users "
        "WHERE group_name IS NOT NULL AND group_name<>'' "
        "GROUP BY group_name ORDER BY n DESC LIMIT ?", (limit,))
    return [r[0] for r in rows]

# ─────────────── утренняя карточка дня ───────────────

LUNCH_CHOICES = ("after2", "after3")


def lunch_for(user_id: int | None, group: str | None) -> str | None:
    """'after2' | 'after3' | None — когда у группы обед по словам человека."""
    if not user_id or not group:
        return None
    row = conn().execute("SELECT lunch FROM group_lunch WHERE user_id=? AND grp=?",
                         (user_id, group)).fetchone()
    return row[0] if row and row[0] in LUNCH_CHOICES else None


def lunch_map(user_id: int) -> dict:
    return {g: l for g, l in conn().execute(
        "SELECT grp, lunch FROM group_lunch WHERE user_id=?", (user_id,))
        if l in LUNCH_CHOICES}


def set_lunch(user_id: int, group: str, lunch: str | None) -> None:
    """None — «не знаю»: забываем выбор, показываем оба времени."""
    if lunch not in LUNCH_CHOICES:
        conn().execute("DELETE FROM group_lunch WHERE user_id=? AND grp=?",
                       (user_id, group))
        return
    conn().execute(
        """INSERT INTO group_lunch (user_id, grp, lunch) VALUES (?, ?, ?)
           ON CONFLICT(user_id, grp) DO UPDATE SET
             lunch=excluded.lunch, updated_at=CURRENT_TIMESTAMP""",
        (user_id, group, lunch))


def morning_on(user_id: int) -> bool:
    """Придёт ли человеку утренняя карточка. По умолчанию — да."""
    row = conn().execute(
        "SELECT COALESCE(morning_off, 0) FROM users WHERE user_id=?",
        (user_id,)).fetchone()
    return not (row and row[0])


def set_morning(user_id: int, on: bool) -> None:
    """
    Включает или выключает утреннюю карточку.

    Хранится отказ, а не согласие: строка в базе есть не у всех, а
    рассылка идёт всем с группой — значит отсутствие записи обязано
    означать «шлём».
    """
    conn().execute(
        "INSERT INTO users (user_id, morning_off) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET morning_off=excluded.morning_off",
        (user_id, 0 if on else 1))


def mirror_on(user_id: int) -> bool:
    """Открывает ли человек приложение запасным входом. По умолчанию — нет."""
    row = conn().execute(
        "SELECT COALESCE(entry_mirror, 0) FROM users WHERE user_id=?",
        (user_id,)).fetchone()
    return bool(row and row[0])


def set_mirror(user_id: int, on: bool) -> None:
    """
    Переключает человека на запасной вход и обратно.

    Здесь хранится согласие, а не отказ — в отличие от утренней
    карточки: прямой путь работает у подавляющего большинства, и
    отсутствие записи обязано означать именно его.
    """
    conn().execute(
        "INSERT INTO users (user_id, entry_mirror) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET entry_mirror=excluded.entry_mirror",
        (user_id, 1 if on else 0))


def mirror_users() -> int:
    """Сколько человек сидит на запасном входе — видно в статистике."""
    return conn().execute(
        "SELECT COUNT(*) FROM users WHERE COALESCE(entry_mirror, 0) = 1"
    ).fetchone()[0]


def mirror_ids() -> list:
    """Кто на запасном входе — им переставляем личную кнопку меню."""
    return [r[0] for r in conn().execute(
        "SELECT user_id FROM users WHERE COALESCE(entry_mirror, 0) = 1")]


def morning_list() -> list:
    """
    Кому слать: всем, у кого выбрана группа и кто не отказался.

    Без группы карточку не собрать, а звать выбирать её сообщением в
    половине восьмого — худшее, что можно сделать с утра.
    """
    return [(r[0], r[1], r[2] or "") for r in conn().execute(
        "SELECT user_id, group_name, morning_at FROM users "
        "WHERE COALESCE(morning_off, 0)=0 AND group_name IS NOT NULL "
        "AND group_name<>'' AND user_id NOT IN "
        "(SELECT user_id FROM roles WHERE blocked=1)")]


def morning_sent(user_id: int, day: str) -> None:
    """Помечает, что за этот день человеку уже написали."""
    conn().execute("UPDATE users SET morning_at=? WHERE user_id=?",
                   (day, user_id))
