# -*- coding: utf-8 -*-
"""
Сторож объявлений ОРИОКС: бот сам говорит, что задали.

А заодно и что поставили: тот же обход спрашивает баллы, правила
сравнения живут в `orioks_grades`.

Объявление преподавателя («Задание к семинару», «Подготовка к ЛР №1») —
единственное место, где в ОРИОКС лежит текст домашнего задания. Оно уже
собирается для экрана «Учёба», но экран открывают, когда задание и так
вспомнили. Смысл появляется от обратного хода: преподаватель написал —
человек узнал, не открывая ничего.

Три правила, из-за которых модуль устроен именно так:

**Первый заход молчит.** У студента к середине семестра два десятка
объявлений, и рассылка «нового» на пустой памяти означала бы двадцать
сообщений подряд. Поэтому первый обход только запоминает, что есть, а
говорить начинает со второго.

**Ночью не пишем.** Преподаватели выкладывают задания и в полночь, но
сообщение в это время — не забота, а побудка. Окно проверок дневное;
объявление, пришедшее ночью, найдётся утром и не пропадёт: память
хранится в базе, а не в счётчике «последних N».

**Молчание ОРИОКС — не повод стирать доступ.** Сессию убирает только
явный отказ (`SessionExpired`), любая другая ошибка означает «попробуем
через полчаса». Иначе человек вводил бы пароль после каждой заминки
института — на эти грабли проект уже наступал.
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time

from . import notify, orioks, orioks_access, orioks_grades, orioks_web
from .db import conn
from .render import esc

log = logging.getLogger("miet.orioks.watch")

# Баллы — раз в полчаса: их ждут, и полтора часа после «поставили» —
# это долго (25.10.2026). Объявления — по-прежнему раз в полтора часа,
# то есть каждый третий круг: их пишут к занятию, а не к минуте, и
# берутся они со страниц сайта — это вдвое больше запросов, чем баллы.
EVERY = 30 * 60
NEWS_EVERY = 3

# Людей обходим по одному, с паузой, поэтому ОРИОКС при любом их числе
# получает от нас не больше одного запроса за раз. Растёт только круг:
# при сотнях людей он может оказаться длиннее EVERY — тогда следующий
# начинается не раньше, чем через REST, и проверки сами становятся реже.
REST = 5 * 60

# Дневное окно по Москве. Начало — до первой пары, конец — раньше, чем
# человек ложится: сообщение о домашнем задании в час ночи ничего не
# меняет, кроме сна.
DAY_FROM, DAY_TO = 8, 22

# Сколько объявлений показываем в одном сообщении. Больше трёх — уже
# полотно, а остальное всё равно лежит в приложении.
IN_MESSAGE = 3

# Пауза между людьми. Telegram терпит около двадцати сообщений в секунду,
# но узкое место здесь не он, а ОРИОКС: обход одного студента — это по
# запросу на каждую его дисциплину.
BETWEEN = 2.0


def stats() -> dict:
    """
    Кто подключил ОРИОКС — для админки: сколько, с какими доступами и
    поспевает ли сторож.
    """
    rows = conn().execute(
        "SELECT l.user_id, l.linked_at, "
        "COALESCE(l.web_cookie, '') <> '', COALESCE(l.notify, 1), "
        "u.username, u.first_name, u.last_name, u.photo_url, u.group_name, "
        "u.last_seen "
        "FROM orioks_links l LEFT JOIN users u ON u.user_id = l.user_id "
        "WHERE l.token IS NOT NULL AND l.token <> '' "
        "ORDER BY l.linked_at DESC").fetchall()
    people = [{"id": r[0], "linked_at": r[1], "web": bool(r[2]),
               "notify": bool(r[3]), "username": r[4], "first_name": r[5],
               "last_name": r[6], "photo_url": r[7], "group": r[8],
               "last_seen": r[9]} for r in rows]
    return {
        "linked": len(people),
        "web": sum(p["web"] for p in people),
        "notify": sum(p["notify"] for p in people),
        "watchers": len(watchers()),
        "every_min": EVERY // 60,
        "news_every_min": EVERY * NEWS_EVERY // 60,
        "last": dict(last),
        "people": people,
    }


def msk_now() -> dt.datetime:
    return dt.datetime.utcnow() + dt.timedelta(hours=3)


def daytime(now: dt.datetime | None = None) -> bool:
    return DAY_FROM <= (now or msk_now()).hour < DAY_TO


# ─────────────────────────── память ───────────────────────────

# Отметка «этого человека уже обходили». Без неё студент, у которого
# объявлений ещё нет вовсе, каждый раз выглядел бы новичком — и первое
# в его жизни объявление молча ушло бы в память вместо лички.
PRIMED = "-"


def seen_ids(user_id: int) -> set:
    return {row[0] for row in conn().execute(
        "SELECT news_id FROM orioks_seen WHERE user_id=?", (user_id,))}


def remember(user_id: int, ids) -> None:
    rows = [(user_id, str(i)) for i in ids if i]
    if not rows:
        return
    with conn().transaction() as c:
        c.executemany(
            "INSERT OR IGNORE INTO orioks_seen (user_id, news_id) VALUES (?, ?)",
            rows)


def forget(user_id: int) -> None:
    """Отключил ОРИОКС — память об объявлениях уходит вместе с доступом."""
    conn().execute("DELETE FROM orioks_seen WHERE user_id=?", (user_id,))


def watchers() -> list:
    """
    Кому есть что сторожить: подключённые и без отказа.

    Сессия сайта для этого не нужна: баллы приходят по токену API. Без
    сессии у человека не проверяются только объявления — `check_user`
    сам его пропустит.
    """
    ids = [row[0] for row in conn().execute(
        "SELECT user_id FROM orioks_links "
        "WHERE token IS NOT NULL AND token<>'' "
        "AND COALESCE(notify, 1)=1")]
    # Раздел закрыт — молчит и сторож: иначе закрытие было бы видимостью.
    return [u for u in ids if orioks_access.allowed_id(u)]


def notify_on(user_id: int) -> bool:
    row = conn().execute("SELECT COALESCE(notify, 1) FROM orioks_links "
                         "WHERE user_id=?", (user_id,)).fetchone()
    return bool(row[0]) if row else False


def set_notify(user_id: int, on: bool) -> None:
    conn().execute("UPDATE orioks_links SET notify=? WHERE user_id=?",
                   (1 if on else 0, user_id))


# ─────────────────────────── сообщение ───────────────────────────

SITE = "https://orioks.miet.ru"


def _link(href: str) -> str:
    # Кавычку в адресе экранируем сами: esc() из render её не трогает
    # (quote=False), а адрес попадает внутрь атрибута href.
    href = str(href or "").replace('"', "%22")
    if href.startswith("http"):
        return href
    return SITE + (href if href.startswith("/") else "/" + href)


# Потолок Telegram — 4096 знаков после разбора разметки. Считаем вместе с
# разметкой и с запасом: так длина заведомо не выйдет за предел.
ROOM = 3900


def _size(text: str) -> int:
    """Длина, как её считает Telegram: эмодзи — за два знака."""
    return len(text.encode("utf-16-le")) // 2


def _pieces(text: str, room: int) -> list:
    """Режет текст на куски по строкам, а длинную строку — по словам."""
    out, cur = [], ""
    for line in text.split("\n"):
        glue = "\n"
        for word in line.split(" "):
            while _size(esc(word)) > room:          # слово длиннее письма
                step = room // 6                    # &quot; — шесть знаков
                if cur:
                    out.append(cur)
                    cur = ""
                out.append(word[:step])
                word = word[step:]
            joined = cur + glue + word if cur else word
            if cur and _size(esc(joined)) > room:
                out.append(cur)
                joined = word
            cur, glue = joined, " "
    if cur:
        out.append(cur)
    return out


CUT = ("…", "...")


def fill_text(cookie: str, it: dict) -> None:
    """
    Добирает полный текст, если список его не дал.

    Длинное ОРИОКС в списке обрывает многоточием, а у части объявлений
    текста там нет вовсе. Открываем страницу ТОЛЬКО тогда: на сайте это
    снимает с объявления пометку «непрочитано».
    """
    text = (it.get("text") or it.get("preview") or "").strip()
    if text and not text.endswith(CUT):
        return
    try:
        whole = orioks_web.news_item(cookie, it.get("href") or "")["text"]
    except orioks_web.WebError as e:
        log.info("объявление %s целиком не открылось: %s", it.get("id"), e)
        return
    if len(whole) > len(text):
        it["text"] = whole


def messages(items: list) -> list:
    """
    Всё новое — целиком, одним сообщением или несколькими.

    Раньше текст резался до 220 знаков, и от большого задания доходило
    только начало. Заголовок бывает бессодержательным («Новость»),
    поэтому главное здесь — именно текст.
    """
    head = ("📌 <b>Новое задание в ОРИОКС</b>" if len(items) == 1
            else f"📌 <b>Новых объявлений: {len(items)}</b>")
    out, cur = [], head

    def add(block: str, glue: str = "\n") -> None:
        nonlocal cur
        if cur and _size(cur + glue + block) > ROOM:
            out.append(cur)
            cur = block
        else:
            cur = cur + glue + block if cur else block

    for it in items[:IN_MESSAGE]:
        subject = esc(it.get("discipline") or "ОРИОКС")
        title = esc(it.get("title") or "Объявление")
        add(f"<b>{subject}</b>\n"
            f'<a href="{esc(_link(it.get("href")))}">{title}</a>', "\n\n")
        text = (it.get("text") or it.get("preview") or "").strip()
        # Влезает рядом с заголовком — одним куском, иначе частями.
        for piece in _pieces(text, ROOM - 400) if text else []:
            add(f"<blockquote>{esc(piece)}</blockquote>")
        author = (it.get("author") or "").strip()
        when = (it.get("date") or "").strip()
        sign = " · ".join(x for x in (author, when) if x)
        if sign:
            add(f"<i>{esc(sign)}</i>")
    if len(items) > IN_MESSAGE:
        add(f"<i>И ещё {len(items) - IN_MESSAGE} — "
            f"в приложении, раздел «Учёба».</i>", "\n\n")
    out.append(cur)
    return out


# ─────────────────────────── обход ───────────────────────────

def _tell_expired(user_id: int) -> None:
    notify.to_user(user_id, (
        "🔑 <b>ОРИОКС попросил войти заново</b>\n\n"
        "Сессия кончилась — это обычное дело. Открой раздел "
        "«Учёба» в приложении и подключись ещё раз, тогда я снова "
        "буду говорить о новых заданиях."))


def check_user(user_id: int, send: bool = True) -> list:
    """
    Один студент: что у него появилось нового.

    Возвращает новые объявления. Первый заход возвращает пустой список и
    только запоминает — иначе подключение ОРИОКС оборачивалось бы
    рассылкой всего семестра разом.

    `send=False` — сухой прогон: ничего не отправляем и ничего не
    запоминаем. Иначе разведка «а что он сейчас видит» съедала бы
    настоящее уведомление: объявление помечено показанным, а показать
    его никто не показал.
    """
    cookie = orioks.cookie_of(user_id)
    if not cookie:
        return []

    try:
        items = orioks_web.course_news(cookie)
    except orioks_web.SessionExpired:
        # Явный отказ: сессия кончилась. Стираем её и говорим об этом
        # один раз — без cookie следующий обход этого человека пропустит.
        if send:
            orioks.drop_cookie(user_id)
            orioks.forget_materials(user_id)
            _tell_expired(user_id)
        return []
    except orioks_web.WebError as e:
        # Институт молчит или сменил вёрстку. Доступ не трогаем: он
        # рабочий, а вот попытка — нет.
        log.info("объявления %s не забрались: %s", user_id, e)
        return []

    known = seen_ids(user_id)
    fresh = [it for it in items if it.get("id") and str(it["id"]) not in known]

    # Первый заход: помечаем всё известным и молчим.
    if not known:
        if send:
            remember(user_id, [PRIMED] + [it.get("id") for it in items])
            log.info("сторож ОРИОКС начал следить за %s (%d объявлений)",
                     user_id, len(items))
        return []

    # Сухой прогон: показали, что видно, и разошлись.
    if not send:
        return fresh
    if not fresh:
        return []

    # Запоминаем ДО отправки: не ушло сообщение — беда невелика, а вот
    # повторять его каждые полтора часа человек не простит.
    remember(user_id, [it.get("id") for it in fresh])
    for it in fresh[:IN_MESSAGE]:
        fill_text(cookie, it)
    for part in messages(fresh):
        if not notify.to_user(user_id, part):
            break                      # начало не дошло — хвост ни к чему
    return fresh


def check_grades(user_id: int, send: bool = True) -> list:
    """
    Один студент: какие баллы появились или исправлены с прошлого обхода.

    Правила те же, что у объявлений: первый заход молчит, `send=False` —
    сухой прогон без записи. Отказ ОРИОКС — не повод что-то стирать:
    токен мог просто не пройти сквозь заминку института.
    """
    token = orioks.token_of(user_id)
    if not token:
        return []
    try:
        # С досыпкой баллов с сайта: API от него отстаёт, и без неё
        # сторож молчал бы о том, что человек уже видит в ОРИОКС.
        had = orioks.cookie_of(user_id)
        data = orioks.with_materials(user_id, orioks.tasks(token))
        if send and had and not orioks.cookie_of(user_id):
            # Сессию стёрли по дороге. Проверка объявлений придёт следом,
            # увидит пустоту и промолчит — сказать об этом можем только мы.
            _tell_expired(user_id)
    except orioks.OrioksError as e:
        log.info("баллы %s не забрались: %s", user_id, e)
        return []
    changed = orioks_grades.diff(user_id, data, save=send)
    if send and changed:
        notify.to_user(user_id, orioks_grades.message(changed, data))
    return changed


# Последний круг — для админки: по нему видно, успевает ли сторож.
last = {"at": "", "people": 0, "secs": 0, "told": 0, "news": False}


def round_once(send: bool = True, news: bool = True) -> int:
    """Обход всех, кто подписан. Возвращает, скольким ушло."""
    told = 0
    started = time.time()
    people = watchers()
    steps = (check_grades, check_user) if news else (check_grades,)
    for uid in people:
        for step in steps:
            # Шаги независимы: сломался разбор объявлений — баллы
            # всё равно должны дойти, и наоборот.
            try:
                if step(uid, send=send):
                    told += 1
            except Exception:                              # noqa: BLE001
                log.exception("сторож ОРИОКС споткнулся на %s", uid)
        time.sleep(BETWEEN)
    if send:
        last.update(at=msk_now().strftime("%d.%m %H:%M"), people=len(people),
                    secs=round(time.time() - started), told=told, news=news)
    return told


def run_in_background() -> threading.Thread:
    """Фоновый сторож. Наружу не падает — бот важнее объявлений."""
    def loop():
        # Ждём дольше остальных задач: при старте контейнера сначала
        # должен подняться опрос Telegram и справочник, а объявления
        # минутой раньше или позже никого не спасают.
        time.sleep(120)
        turn = 0
        while True:
            started = time.time()
            try:
                if daytime():
                    round_once(news=turn % NEWS_EVERY == 0)
                    turn += 1
            except Exception:
                log.exception("обход ОРИОКС сорвался")
            time.sleep(max(REST, EVERY - (time.time() - started)))

    t = threading.Thread(target=loop, name="orioks-watch", daemon=True)
    t.start()
    return t
