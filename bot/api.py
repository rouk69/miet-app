# -*- coding: utf-8 -*-
"""
HTTP-API мини-приложения: приём событий и всё, что показывает админка.

Живёт внутри процесса бота отдельным потоком. Отдельный сервис не заводим
намеренно: данные у них общие (одна SQLite в DATA_DIR), а два процесса,
пишущих в одну базу на сетевом томе, — это блокировки на ровном месте.

Кто ты — решает подпись Telegram, а не наше слово. Каждый запрос из
приложения несёт заголовок X-Init-Data (строка Telegram.WebApp.initData),
она проверяется HMAC на токене бота (bot/auth.py). Ни кук, ни сессий,
ни собственных токенов здесь нет: подделать initData без токена бота
нельзя, а срок жизни у неё ограничен.

Права проверяются ТОЛЬКО здесь. Мини-приложение прячет кнопку админки,
но это украшение: любой может открыть её вручную, поэтому каждый
admin-маршрут сам спрашивает роль.
"""
from __future__ import annotations

import base64
import binascii
import functools
import gzip
import json
import logging
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import analytics, appconf, auth, directory, help_board, notify
from . import (oops, orioks, orioks_access, orioks_grades, orioks_homework,
               orioks_watch, orioks_web, posts)
from . import morning
from . import paths, raffle, render, storage, uptime
from . import webapp as webapp_watch
from . import rich
from . import schedule_api as schedule
from . import media as mediastore

log = logging.getLogger("miet.api")

# Amvera пускает наружу только 80-й порт — там домен проекта и заканчивается.
# Локально его слушать нельзя без прав администратора, поэтому при отладке
# порт переопределяется переменной PORT (см. .env.example).
PORT = int(os.environ.get("PORT") or 80)

# Откуда разрешено обращаться. По умолчанию любой источник: личных данных
# API не отдаёт никому, кроме владельца подписанной initData, а мини-апп
# может открываться и с github.io, и с локального сервера при отладке.
ALLOW_ORIGIN = os.environ.get("ALLOW_ORIGIN", "*").strip() or "*"

# Обычный запрос — это несколько сотен байт JSON. Крупное тело бывает
# ровно в одном месте: пост с картинкой, приезжающей строкой base64
# (плюс треть объёма на кодирование к пяти мегабайтам файла).
MAX_BODY = 64 * 1024
MAX_BODY_UPLOAD = 8 * 1024 * 1024
UPLOAD_PATHS = ("/api/posts",)


def admin_ids() -> set:
    """
    Корневые админы из переменной окружения: ADMIN_IDS=123,456.

    Читается на каждый запрос, а не один раз при импорте, — чтобы правка
    переменной в панели Amvera подхватывалась перезапуском контейнера, а в
    тестах её можно было подменить без перезагрузки модуля.
    """
    out = set()
    for chunk in re.split(r"[,\s]+", os.environ.get("ADMIN_IDS", "")):
        if chunk.strip().lstrip("-").isdigit():
            out.add(int(chunk))
    return out


# ─────────────────────────── маршруты ───────────────────────────

AUTH_ERRORS = {
    "empty": "Telegram не передал подпись — откройте приложение из бота",
    "signature": "Подпись Telegram не сошлась",
    "expired": "Подпись Telegram устарела — закройте приложение и откройте снова",
    "user": "В подписи Telegram нет пользователя",
}

# Когда кого последний раз писали в журнал: отказ повторяется на каждый
# запрос, и без этого один человек за минуту заваливал бы журнал строками.
_auth_logged: dict = {}
_AUTH_LOG_EVERY = 60


def _actor(init_data: str):
    """Возвращает ((профиль Telegram, права), "") или (None, причина отказа)."""
    token = os.environ.get("BOT_TOKEN", "").strip()
    user, reason = auth.check_init_data(init_data, token)
    if not user:
        who = auth.unverified_id(init_data)
        now = time.time()
        if now - _auth_logged.get((who, reason), 0) > _AUTH_LOG_EVERY:
            _auth_logged[(who, reason)] = now
            log.info("подпись отвергнута: id=%s причина=%s длина=%d", who, reason, len(init_data or ""))
        return None, reason
    return (user, analytics.identity(int(user.get("id") or 0), admin_ids())), ""


def handle(method: str, path: str, query: dict, body: dict, init_data: str):
    """
    Разбор запроса без единого обращения к сокету — чтобы то же самое можно
    было прогнать в тестах, не поднимая сервер и не ходя через localhost
    (на машине автора он завёрнут в системный прокси и отвечает 502).

    Возвращает (код ответа, объект для JSON).
    """
    if path == "/api/health":
        # Версия клиента, которую бот считает текущей: её он и
        # подставляет в адрес кнопки меню. Рядом — та, что лежит у него
        # на диске: они расходятся, когда клиент выложили без выкладки
        # бота, и это нормальный, ожидаемый случай, а не поломка.
        # Рядом — здоровье самого процесса: сколько живём и сколько раз
        # поднимались за сутки. Без этого жалоба «не открылось» не
        # разбирается вовсе: закрытое соединение выглядит одинаково и
        # когда перезапускался контейнер, и когда до нас не дошёл чужой
        # VPN, а лечится это совершенно по-разному.
        answer = {"ok": True, "webapp": webapp_watch.version(),
                  "webapp_on_disk": paths.webapp_version()}
        answer.update(uptime.state())
        return 200, answer

    who, reason = _actor(init_data)
    if not who:
        return 401, {"error": AUTH_ERRORS.get(reason, AUTH_ERRORS["signature"]), "reason": reason}
    user, me = who
    uid = int(user["id"])

    if path == "/api/morning" and method == "POST":
        # Утренняя карточка: включает её человек сам. Сообщение в
        # половине восьмого — вещь личная, и рассылки «всем, у кого есть
        # группа» здесь нет и не будет.
        on = bool(body.get("on"))
        storage.set_morning(uid, on)
        return 200, {"ok": True, "morning": on}

    if path == "/api/lunch" and method == "POST":
        # Когда у группы обед — общий выбор бота и приложения: указал в
        # одном месте, время 3-й пары поправилось в обоих.
        group = str(body.get("group") or "").strip()[:40]
        if not group:
            return 400, {"error": "Нужна группа"}
        lunch = body.get("lunch")
        storage.set_lunch(uid, group, lunch if lunch in storage.LUNCH_CHOICES else None)
        return 200, {"ok": True, "lunch": storage.lunch_map(uid)}

    if path == "/api/schedule" and method == "GET":
        # Приложение ходит за расписанием сюда, а не на miet.ru напрямую.
        # Причин две. Сайт института отвечает не всем и не всегда — с
        # части мобильных сетей он просто недоступен, и человек видел
        # ошибку на пустом месте. И у бота есть кеш: он отдаёт то же
        # расписание мгновенно, а сам ходит за свежим в фоне.
        group = (query.get("group", [""])[0] or "").strip()
        if not group:
            return 400, {"error": "Нужна группа"}
        try:
            data = schedule.fetch_schedule(group)
        except Exception as e:                          # noqa: BLE001
            # Приложение переживёт: у него есть свой запасной путь —
            # сходить на miet.ru самому и своя вчерашняя копия.
            return 502, {"error": f"Расписание недоступно: {e}"}
        return 200, {"ready": True, **data}

    if path == "/api/me" and method == "GET":
        return 200, _me(user, me)

    if path == "/api/oops" and method == "POST":
        # Поломку принимаем от любого вошедшего и почти ничего с ней не
        # делаем: складываем по отпечатку. Отказ в ответе не страшен —
        # клиент на него не смотрит, у него и так уже что-то сломалось.
        if me["blocked"]:
            return 200, {"ok": False}
        return 200, oops.report(uid, body)

    if path == "/api/track" and method == "POST":
        return _track(user, me, body)

    if path.startswith("/api/directory/") and method == "GET":
        return _directory(path, query)

    if path.startswith("/api/orioks"):
        return _orioks(path, method, body, uid, me)

    if path == "/api/help" or path.startswith("/api/help/"):
        if method == "POST" and not me["blocked"]:
            analytics.touch(user, source="app")
        return _help(path, method, query, body, uid, me)

    if path == "/api/raffle" or path.startswith("/api/raffle/"):
        # Ссылку человек отправляет от своего имени, и в таблице стоит его
        # имя: профиль должен быть в базе к этому моменту, а не приехать
        # потом вместе с событиями.
        if not me["blocked"]:
            analytics.touch(user, source="app")
        return _raffle(path, method, query, body, uid, me)

    if path.startswith("/api/admin/"):
        return _admin(path, method, query, body, uid, me)

    if (path == "/api/feed" or path.startswith("/api/posts")
            or path.startswith("/api/comments")):
        # Всё, что человек оставляет после себя, подписано им: профиль
        # должен быть в базе до того, как понадобится. Раньше он попадал
        # туда только вместе с событиями, и у автора комментария, чей
        # клиент не успел их отправить, не было даже ника.
        if method == "POST" and not me["blocked"]:
            analytics.touch(user, source="app")
        return _feed(path, method, query, body, uid, me)

    return 404, {"error": "Нет такого маршрута"}


def _me(user: dict, me: dict) -> dict:
    saved = storage.get_user(int(user["id"]))
    return {
        "id": me["id"],
        "role": me["role"],
        "perms": me["perms"],
        "sections": me["sections"],
        "blocked": me["blocked"],
        "is_admin": me["is_admin"],
        "can_stats": analytics.can(me, "stats"),
        # Право писать даёт либо выданное разрешение, либо режим
        # «писать могут все», включённый владельцем.
        "can_write": _may_write(me),
        "premoderate": _waits_approval(me),
        "can_moderate": analytics.can(me, "posts_moderate"),
        "can_anon": analytics.can(me, "posts_anon"),
        "can_delete": analytics.can(me, "posts_delete"),
        "can_pin": analytics.can(me, "posts_pin"),
        "can_clean_comments": analytics.can(me, "comments_delete"),
        # Видит ли человек розыгрыш. Решает сервер, а не клиент: плитка,
        # спрятанная только в интерфейсе, всё равно осталась бы доступной
        # тому, кто откроет экран по имени.
        "raffle": _raffle_visible(me),
        # Открыт ли он всем — отдельно от «видишь ли ты его»:
        # владелец видит раздел и закрытым, и ему нужно знать,
        # что людям он пока не показан.
        "raffle_open": appconf.get("raffle_on"),
        "orioks": bool(orioks.token_of(me["id"])),
        # Открыт ли раздел «Учёба». Решает сервер: спрятанная плитка
        # без проверки на сервере ничего бы не закрывала.
        "orioks_access": orioks_access.allowed(me),
        "orioks_open": appconf.get(orioks_access.FLAG),
        # Владелец из ADMIN_IDS: только он выдаёт доступ к «Учёбе».
        "root": bool(me.get("root")),
        "morning": storage.morning_on(me["id"]),
        # Обед групп (время 3-й пары) — общий с ботом.
        "lunch": storage.lunch_map(me["id"]),
        "label": _label(me),
        # Группа с сервера: человек выбрал её в боте — приложение подхватит
        # её на другом устройстве, и наоборот.
        "group": saved.get("group"),
    }


def _may_write(me: dict) -> bool:
    return analytics.can(me, "posts_write") or appconf.get("posts_open")


def _waits_approval(me: dict) -> bool:
    """
    Пойдёт ли пост этого человека в очередь.

    Режим премодерации не распространяется на тех, кто сам разбирает
    очередь: отправлять пост на одобрение самому себе бессмысленно, а
    очередь из собственных записей мешает увидеть чужие.
    """
    return (appconf.get("posts_premoderate")
            and not analytics.can(me, "posts_moderate"))


def _label(me: dict) -> str:
    """Как подписывается автор поста: должностью, а не именем."""
    if me["root"]:
        return "Владелец"
    if me["is_admin"]:
        return "Админ"
    if me["role"] == "moderator":
        return "Модератор"
    return "Студент"


def _directory(path: str, query: dict):
    """
    Справочник преподавателей и аудиторий. Открыт всем, кто вошёл: это
    то же расписание, что и так лежит на miet.ru, только повёрнутое
    другой стороной.
    """
    q = (query.get("q", [""])[0] or "").strip()
    name = (query.get("name", [""])[0] or "").strip()

    if path == "/api/directory/teachers":
        return 200, {"teachers": directory.teachers(q), "meta": directory.meta()}

    if path == "/api/directory/teacher" and name:
        found = directory.teacher_schedule(name)
        if not found["slots"]:
            return 404, {"error": "Такого преподавателя в расписании нет"}
        return 200, found

    if path == "/api/directory/rooms":
        return 200, {"rooms": directory.rooms(q), "meta": directory.meta()}

    if path == "/api/directory/free":
        # Слот считает клиент: он знает и время, и неделю цикла с личной
        # поправкой человека. Сервер её не знает и знать не должен —
        # поправка живёт у каждого своя.
        def num(key, lo, hi, default):
            raw = (query.get(key, [""])[0] or "").strip()
            try:
                return max(lo, min(hi, int(raw)))
            except ValueError:
                return default
        return 200, {
            **directory.free_rooms(num("week", 0, 3, 0), num("day", 1, 6, 1),
                                   num("pair", 1, 8, 1)),
            "meta": directory.meta(),
        }

    if path == "/api/directory/room" and name:
        found = directory.room_schedule(name)
        if not found["slots"]:
            return 404, {"error": "Такой аудитории в расписании нет"}
        return 200, found

    return 404, {"error": "Нет такого маршрута"}


def _orioks(path: str, method: str, body: dict, uid: int, me: dict):
    """
    Личное подключение к ОРИОКС: задания, сроки и баллы.

    Данные здесь строго свои: токен привязан к человеку, и чужие задания
    получить нельзя даже владельцу — в ОРИОКС ходим под токеном того, кто
    спрашивает, и ничьим больше.
    """
    if me["blocked"]:
        return 403, {"error": "Доступ закрыт"}

    # Раздел закрыт всем, кроме владельца и тех, кому он выдан. Отключить
    # ОРИОКС можно и закрытому: забрать свой токен — его право всегда.
    if not orioks_access.allowed(me) and path != "/api/orioks/unlink":
        return 403, {"error": "Раздел «Учёба» пока закрыт"}

    if path == "/api/orioks" and method == "GET":
        token = orioks.token_of(uid)
        if not token:
            return 200, {"linked": False}
        watch = orioks_watch.notify_on(uid)
        try:
            return 200, {"linked": True, "notify": watch,
                         "tasks": orioks.with_materials(uid, orioks.tasks(token)),
                         # Какие баллы сторож видел выставленными недавно:
                         # ключ точки → когда (UTC). Приложение по ним
                         # собирает блок «Новые баллы».
                         "recent": orioks_grades.recent(uid),
                         # Сдача работ — фундамент, виден только владельцу.
                         "homework_beta": uid in admin_ids()}
        except orioks.OrioksError as e:
            # Токен мог протухнуть или быть отозван — тогда честнее
            # предложить подключиться заново, чем показывать ошибку.
            return 200, {"linked": True, "notify": watch, "error": str(e)}

    if path == "/api/orioks/link" and method == "POST":
        login = (body.get("login") or "").strip()
        password = body.get("password") or ""
        if not login or not password:
            return 400, {"error": "Нужны логин и пароль от ОРИОКС"}
        try:
            token = orioks.get_token(login, password)
        except orioks.OrioksError as e:
            return 400, {"error": str(e)}
        orioks.save_token(uid, token)
        # Второй вход — в веб-версию: текст домашнего задания есть только
        # там, API отдаёт голое название. Не вышло — не беда, задания
        # покажутся без текста, поэтому подключение из-за этого не рвём.
        try:
            orioks.save_cookie(uid, orioks_web.sign_in_cookie(login, password))
        except orioks_web.WebError as e:
            log.info("веб-версия ОРИОКС не пустила: %s", e)
        # Пароль дальше этой строки не идёт: в базе только токен и cookie.
        del password
        try:
            return 200, {"ok": True, "linked": True,
                         "tasks": orioks.with_materials(uid, orioks.tasks(token))}
        except orioks.OrioksError as e:
            return 200, {"ok": True, "linked": True, "error": str(e)}

    if path == "/api/orioks/news":
        # Объявления преподавателей — то, что студент и называет
        # домашним заданием. Ходим под сессией того, кто спрашивает:
        # чужие объявления недоступны никому, включая владельца.
        cookie = orioks.cookie_of(uid)
        if not cookie:
            return 200, {"web": False, "news": []}
        item = (body.get("item") or "").strip()
        try:
            if item:
                return 200, {"web": True,
                             "item": orioks_web.news_item(cookie, item)}
            # Полный текст нужен сторожу; приложение берёт его по нажатию.
            return 200, {"web": True, "news": [
                {k: v for k, v in n.items() if k != "text"}
                for n in orioks.announcements(uid)]}
        except orioks_web.SessionExpired:
            orioks.drop_cookie(uid)
            return 200, {"web": False, "news": [],
                         "error": "Доступ к сайту ОРИОКС кончился — "
                                  "подключи его заново"}
        except orioks_web.WebError as e:
            return 200, {"web": True, "news": [], "error": str(e)}

    if path == "/api/orioks/notify" and method == "POST":
        # Подписка на объявления преподавателей. Отдельным маршрутом, а
        # не полем настроек: она про чужой сервис и живёт рядом с
        # доступом к нему — отключил ОРИОКС, и подписка ушла с ним.
        if not orioks.token_of(uid):
            return 400, {"error": "ОРИОКС не подключён"}
        on = bool(body.get("on"))
        orioks_watch.set_notify(uid, on)
        return 200, {"ok": True, "notify": on}

    if path == "/api/orioks/raw" and method == "GET":
        # Свои же данные в сыром виде: нужно, когда экран показывает
        # непонятное и надо увидеть, что на самом деле прислал ОРИОКС.
        token = orioks.token_of(uid)
        if not token:
            return 400, {"error": "ОРИОКС не подключён"}
        return 200, orioks.raw_dump(token)

    if path == "/api/orioks/homework":
        # Сдача работ в ОРИОКС. Пока это фундамент: открыт ТОЛЬКО
        # владельцам из ADMIN_IDS — не полным админам и не по праву.
        # Остальным маршрута как будто нет, 404, а не 403: незачем
        # сообщать, что он существует.
        if uid not in admin_ids():
            return 404, {"error": "Нет такого маршрута"}
        cookie = orioks.cookie_of(uid)
        if not cookie:
            return 200, {"web": False, "error": "Нужен вход на сайт ОРИОКС — "
                                                "переподключи ОРИОКС в разделе «Учёба»"}
        try:
            if method == "GET":
                return 200, {"web": True,
                             "threads": orioks_homework.threads(cookie),
                             "form": orioks_homework.form(cookie)}
            if method == "POST":
                # Отправка уходит преподавателю по-настоящему: без явного
                # подтверждения из клиента не отправляем ничего.
                if body.get("confirm") is not True:
                    return 400, {"error": "Нужно подтверждение отправки"}
                return 200, orioks_homework.submit(cookie, body)
        except ValueError as e:
            return 400, {"error": str(e)}
        except orioks_web.SessionExpired:
            orioks.drop_cookie(uid)
            return 200, {"web": False, "error": "ОРИОКС попросил войти заново"}
        except orioks_web.WebError as e:
            return 502, {"error": str(e)}
        return 405, {"error": "Метод не поддерживается"}

    if path == "/api/orioks/unlink" and method == "POST":
        token = orioks.token_of(uid)
        if token:
            orioks.revoke(token)
        orioks.forget(uid)
        orioks.forget_materials(uid)
        # Память о показанных объявлениях уходит вместе с доступом:
        # держать её после отключения не за чем, а при следующем
        # подключении она бы молча съела первую рассылку.
        orioks_watch.forget(uid)
        orioks_grades.forget(uid)
        return 200, {"ok": True, "linked": False}

    return 404, {"error": "Нет такого маршрута"}


HELP_PATH = re.compile(r"^/api/help/(\d+)/(close|reopen|delete)$")


def _help(path: str, method: str, query: dict, body: dict, uid: int, me: dict):
    """Доска взаимопомощи. Читают все вошедшие, пишут тоже — это её смысл."""
    if me["blocked"]:
        return 403, {"error": "Доступ закрыт"}
    manager = analytics.can(me, "help_manage")

    if path == "/api/help" and method == "GET":
        out = help_board.board(kind=(query.get("kind", [""])[0] or ""),
                               q=(query.get("q", [""])[0] or "").strip())
        out["mine"] = help_board.mine(uid)
        out["can_manage"] = manager
        return 200, out

    if path == "/api/help" and method == "POST":
        try:
            offer = help_board.create(
                uid, body.get("kind") or "need", body.get("subject") or "",
                body.get("text") or "", body.get("price") or "free")
        except help_board.Refused as e:
            return 400, {"error": str(e)}
        return 200, {"ok": True, "offer": offer}

    m = HELP_PATH.match(path)
    if m and method == "POST":
        offer_id, what = int(m.group(1)), m.group(2)
        offer = help_board.one(offer_id)
        if not offer:
            return 404, {"error": "Объявление не найдено"}
        # Своё объявление человек ведёт сам: закрыть, открыть заново,
        # убрать. Чужие — только тот, кому выдана уборка раздела.
        if offer["author_id"] != uid and not manager:
            return 403, {"error": "Это чужое объявление"}
        if what == "close":
            help_board.close(offer_id)
        elif what == "reopen":
            help_board.reopen(offer_id)
        else:
            help_board.delete(offer_id)
        return 200, {"ok": True}

    return 404, {"error": "Нет такого маршрута"}


def _track(user: dict, me: dict, body: dict):
    """Приём событий из приложения. Заблокированным ничего не пишем."""
    if me["blocked"]:
        return 403, {"error": "Доступ закрыт"}
    analytics.touch(user, source="app")
    uid = int(user["id"])

    group = (body.get("group") or "").strip()
    if group:
        storage.set_group(uid, group, user.get("username"))

    events = body.get("events")
    if isinstance(events, list):
        # Пачку ограничиваем: подписанная initData живёт сутки, и без
        # потолка ею можно было бы залить базу событиями за один запрос.
        batch = [(ev.get("kind"), ev.get("name") or "")
                 for ev in events[:50]
                 if isinstance(ev, dict)
                 and ev.get("kind") in ("open", "tab", "screen")]
        analytics.note_many(uid, batch)

    _learn_entry(uid, body.get("entry"))
    return 200, {"ok": True}


# Кто переставляет человеку кнопку меню, когда вход сменился. Ставит
# main: писать в Telegram отсюда нельзя — импорт main замкнул бы круг.
on_entry = None


def _learn_entry(uid: int, entry) -> None:
    """
    Вход в приложение подбирается сам.

    Раньше прямой или запасной вход человек выбирал командой /fix — а до
    неё доходили единицы: остальные видели пустую «Статистику» и «Учёбу»
    и решали, что приложение сломано (25.10.2026). Теперь приложение
    сообщает, какая дорога у него не довела и какая ответила, и бот
    ведёт кнопки по той, что ответила. Меняем только при явном отказе
    одной дороги: «сработала первая же» ничего не говорит о второй.
    """
    if not isinstance(entry, dict) or not webapp_watch.mirror_url():
        return
    failed = entry.get("failed") or []
    works = entry.get("works")
    if not isinstance(failed, list) or works not in ("direct", "mirror"):
        return
    if works in failed:
        return
    want = works == "mirror"
    if ("mirror" if not want else "direct") not in failed:
        return
    _set_entry(uid, want)


def learn_route(headers, init_data: str) -> None:
    """
    Тот же подбор входа — по самому запросу, без отчёта приложения.

    Нужен тем, у кого открывается старая копия приложения из памяти
    телефона: прямой путь закрыт, свежая страница не приезжает, и
    отчитаться о дорогах ей нечем — а данные она уже берёт через
    зеркало. Так это и видно: запрос пришёл через воркер (Cloudflare
    ставит его подзапросам заголовок CF-Worker), а страница, судя по
    Origin, открыта прямым адресом. Значит, прямой у человека не довёл.
    И наоборот: страница с зеркала, а запрос пришёл прямо (25.10.2026).
    """
    mirror = webapp_watch.mirror_url()
    origin = (headers.get("Origin") or "").rstrip("/")
    if not mirror or not origin:
        return
    via_mirror = bool(headers.get("CF-Worker"))
    if via_mirror and origin == webapp_watch.app_url():
        want = True
    elif not via_mirror and origin == mirror:
        want = False
    else:
        return
    user, _ = auth.check_init_data(init_data, os.environ.get("BOT_TOKEN", "").strip())
    if user and user.get("id"):
        _set_entry(int(user["id"]), want)


def _set_entry(uid: int, want: bool) -> None:
    if storage.mirror_on(uid) == want:
        return
    storage.set_mirror(uid, want)
    log.info("вход для %s подобран сам: %s", uid, "запасной" if want else "обычный")
    if on_entry:
        # Отдельным потоком: Telegram может отвечать секундами, а ответа
        # на /api/track ждёт закрывающееся приложение.
        threading.Thread(target=on_entry, args=(uid,), daemon=True,
                         name="entry-menu").start()


POST_PATH = re.compile(
    r"^/api/posts/(\d+)(/read|/react|/vote|/pin|/delete|/comments)?$")
COMMENT_PATH = re.compile(r"^/api/comments/(\d+)/delete$")


def _feed(path: str, method: str, query: dict, body: dict, uid: int, me: dict):
    """Лента и всё, что с постами делают: чтение, реакции, голоса, правка."""
    if me["blocked"]:
        return 403, {"error": "Доступ закрыт"}
    group = storage.get_user(uid).get("group") or ""
    # Автор анонимного поста виден только тем, кто разбирает жалобы.
    deep = analytics.can(me, "posts_moderate")
    # Полный админ видит ленту целиком, включая адресные объявления чужим
    # группам: это его приложение, и слепых зон в нём быть не должно.
    # Права на чужую анонимность это по-прежнему не даёт — она отдельно.
    everything = me["is_admin"]

    if path == "/api/feed" and method == "GET":
        return 200, posts.feed(
            uid, group,
            limit=int(query.get("limit", ["20"])[0] or 20),
            offset=int(query.get("offset", ["0"])[0] or 0),
            can_see_authors=deep, see_all=everything)

    if path == "/api/posts" and method == "POST":
        if not _may_write(me):
            return 403, {"error": "Нет права писать посты"}
        media = ""
        if body.get("image"):
            try:
                media = _save_image(body["image"])
            except ValueError as e:
                return 400, {"error": str(e)}
        try:
            post = posts.create(
                uid,
                body.get("text") or "",
                title=body.get("title") or "",
                groups=body.get("groups") or [],
                options=body.get("options") or [],
                anon=bool(body.get("anon")),
                media=media,
                author_label=_label(me),
                may_publish_anon=analytics.can(me, "posts_anon"),
                premoderate=_waits_approval(me))
        except posts.Refused as e:
            return 400, {"error": str(e)}
        return 200, {"ok": True, "post": post,
                     "pending": post["status"] == "pending"}

    m = COMMENT_PATH.match(path)
    if m and method == "POST":
        return _delete_comment(int(m.group(1)), uid, me)

    m = POST_PATH.match(path)
    if not m:
        return 404, {"error": "Нет такого маршрута"}
    post_id, tail = int(m.group(1)), m.group(2)

    # Видимость проверяется до всего остального: закрытый пост нельзя ни
    # прочитать, ни отметить реакцией, ни проголосовать в нём.
    #
    # Послабление только для уборки и закрепления: записи со статусом
    # pending и rejected обычную проверку не проходят, и без этого мусор
    # из очереди нельзя было даже удалить — отклонить можно, а
    # отклонённое лежало в базе вечно. На чтение это не распространяется:
    # иначе модератор получил бы доступ к адресным постам чужих групп,
    # которых он видеть не должен.
    keeper = (tail in ("/delete", "/pin")
              and (analytics.can(me, "posts_moderate")
                   or analytics.can(me, "posts_delete")
                   or analytics.can(me, "posts_pin")))
    post = posts.one(post_id, uid, group, can_see_authors=deep,
                     see_all=everything, force=keeper)
    if not post:
        return 404, {"error": "Пост не найден"}

    if tail is None and method == "GET":
        return 200, post

    if tail == "/read" and method == "POST":
        posts.mark_read(post_id, uid)
        return 200, {"ok": True}

    if tail == "/react" and method == "POST":
        try:
            now = posts.react(post_id, uid, body.get("emoji") or "")
        except posts.Refused as e:
            return 400, {"error": str(e)}
        return 200, {"ok": True, "my_reaction": now,
                     "post": posts.one(post_id, uid, group, can_see_authors=deep, see_all=everything)}

    if tail == "/vote" and method == "POST":
        try:
            posts.vote(post_id, uid, int(body.get("option") or 0))
        except (posts.Refused, ValueError, TypeError) as e:
            return 400, {"error": str(e) or "Неверный вариант"}
        return 200, {"ok": True,
                     "post": posts.one(post_id, uid, group, can_see_authors=deep, see_all=everything)}

    if tail == "/comments":
        # Комментировать может любой, кто видит пост: право на чтение и
        # право на голос здесь одно и то же. Заблокированные отсечены выше.
        # Ник автора комментария — для связи, когда нужно разобраться:
        # владельцу и тем, кому выдана уборка комментариев.
        contacts = me["is_admin"] or analytics.can(me, "comments_delete")
        if method == "GET":
            return 200, {"comments": posts.comments_of(post_id,
                                                       with_contacts=contacts),
                         "can_moderate": analytics.can(me, "comments_delete"),
                         "contacts": contacts}
        if method == "POST":
            try:
                comment = posts.add_comment(post_id, uid, body.get("text") or "",
                                            author_label=_label(me),
                                            reply_to=body.get("reply_to"))
            except posts.Refused as e:
                return 400, {"error": str(e)}
            # Если автор поста и автор комментария, на который отвечают,
            # — один человек, письмо должно уйти одно.
            _tell_author(post, comment, skip=_tell_parent(comment))
            return 200, {"ok": True, "comment": comment,
                         "post": posts.one(post_id, uid, group,
                                           can_see_authors=deep,
                                           see_all=everything)}

    if tail == "/pin" and method == "POST":
        if not analytics.can(me, "posts_pin"):
            return 403, {"error": "Нет права закреплять посты"}
        posts.set_pinned(post_id, bool(body.get("pinned")))
        return 200, {"ok": True, "pinned": bool(body.get("pinned"))}

    if tail == "/delete" and method == "POST":
        # Свой пост человек убирает сам — это не модерация, а право на своё.
        if not (post["mine"] or analytics.can(me, "posts_delete")):
            return 403, {"error": "Нет права удалять посты"}
        media = post.get("media")
        posts.delete(post_id)
        if media:
            mediastore.forget(media)
        return 200, {"ok": True}

    return 404, {"error": "Нет такого маршрута"}


def _delete_comment(comment_id: int, uid: int, me: dict):
    """Свой комментарий убирает автор, чужие — тот, кому выдано право."""
    comment = posts.comment_one(comment_id)
    if not comment:
        return 404, {"error": "Комментарий не найден"}
    if comment["author_id"] != uid and not analytics.can(me, "comments_delete"):
        return 403, {"error": "Нет права удалять комментарии"}
    posts.delete_comment(comment_id)
    return 200, {"ok": True}


def _tell_author(post: dict, comment: dict, skip=frozenset()) -> None:
    """
    Сообщает автору поста, что его прокомментировали.

    Себе не пишем, новостям с сайта писать некому, а у анонимного поста
    автор известен серверу — он и получит письмо: скрыт он от читателей,
    а не от собственного приложения.
    """
    author = post.get("author_id")
    if not author or author == comment["author_id"] or author in skip:
        return
    head = (post.get("title") or post.get("text") or "").strip()
    notify.to_user(author,
                   "💬 <b>Новый комментарий</b>\n\n"
                   f"{render.esc(comment['author_name'])}: "
                   f"{render.esc(comment['text'][:300])}\n\n"
                   f"К записи: {render.esc(head[:120]) or 'без заголовка'}")


def _tell_parent(comment: dict) -> set:
    """Сообщает человеку, что ему ответили. Возвращает, кому написали."""
    if not comment.get("reply_to"):
        return set()
    parent = posts.comment_one(comment["reply_to"])
    if not parent or parent["author_id"] == comment["author_id"]:
        return set()
    notify.to_user(parent["author_id"],
                   "↩️ <b>Вам ответили</b>\n\n"
                   f"{render.esc(comment['author_name'])}: "
                   f"{render.esc(comment['text'][:300])}\n\n"
                   f"На ваш комментарий: {render.esc(parent['text'][:120])}")
    return {parent["author_id"]}


def _save_image(raw: str) -> str:
    """
    Принимает картинку строкой base64 (с префиксом data: или без).

    Не multipart намеренно: разбор multipart в http.server пришлось бы
    писать руками, а весь остальной API говорит на JSON. Плата — треть
    лишнего объёма на кодирование, и она учтена в лимите.
    """
    payload = raw.split(",", 1)[1] if raw.startswith("data:") else raw
    if len(payload) > mediastore.MAX_BYTES * 4 // 3 + 1024:
        raise ValueError("Файл слишком большой")
    try:
        blob = base64.b64decode(payload, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Картинка не разобралась")
    return mediastore.store(blob)


USER_PATH = re.compile(r"^/api/admin/users/(\d+)(/role|/block)?$")
MOD_PATH = re.compile(r"^/api/admin/posts/(\d+)/(approve|reject)$")


def _raffle_visible(me: dict) -> bool:
    """
    Видит ли человек раздел вообще.

    Пока владелец не открыл розыгрыш всем, раздел существует только для
    админов: так его можно собрать, пройти целиком самому и открыть,
    когда он готов, а не «почти готов».
    """
    return bool(appconf.get("raffle_on") or me.get("is_admin"))


def _raffle(path: str, method: str, query: dict, body: dict, uid: int, me: dict):
    """
    Розыгрыш: своя ссылка, свой счёт, общая таблица.

    Закрытому разделу отвечаем 404, а не 403: «нет такого раздела» —
    правда для всех, кому он не открыт, а 403 сообщал бы, что раздел
    существует, и подсказывал бы, что скоро появится.
    """
    if not _raffle_visible(me):
        return 404, {"error": "Нет такого раздела"}
    if me["blocked"]:
        return 403, {"error": "Доступ закрыт"}

    if path == "/api/raffle" and method == "GET":
        return 200, raffle.state_for(
            uid, can_moderate=analytics.can(me, "users_block"))

    if path == "/api/raffle/board" and method == "GET":
        limit = int((query.get("limit", ["20"])[0] or "20").strip() or 20)
        # Метки подозрительности видит только тот, кто разбирает спорные
        # приглашения: рядом с чужим именем это обвинение, а не факт.
        return 200, raffle.board(uid, limit,
                                 with_marks=analytics.can(me, "users_block"))

    if path == "/api/raffle/join" and method == "POST":
        # Вход через мини-приложение: ссылку открыли кнопкой «Открыть»,
        # и код приехал в start_param, а не в /start боту. Бот в этом
        # случае человека не видел вовсе.
        code = str(body.get("code") or "").strip().lower()
        got = raffle.attach({
            "id": uid,
            "username": (body.get("username") or ""),
            "premium": bool(body.get("premium")),
            "photo": bool(body.get("photo")),
        }, code, source="app")
        # Ответ одинаковый и когда закрепили, и когда нет: приглашённому
        # незачем знать, засчитали ли его очко кому-то другому.
        return 200, {"ok": True, "attached": bool(got.get("ok"))}

    return 404, {"error": "Нет такого маршрута"}


def _admin_raffle(path: str, method: str, query: dict, body: dict, me: dict):
    """
    Розыгрыш глазами владельца: кого награждать и что посмотреть руками.

    Права те же, что на блокировку людей (`users_block`): снять чужое
    приглашение — это решение о человеке, а не просмотр статистики.
    """
    if not analytics.can(me, "users_block"):
        return 403, {"error": "Нужно право управлять пользователями"}

    if path == "/api/admin/raffle" and method == "GET":
        who = (query.get("inviter", [""])[0] or "").strip()
        if who.lstrip("-").isdigit():
            return 200, {"invites": raffle.invites_of(int(who))}
        return 200, raffle.overview()

    if path == "/api/admin/raffle" and method == "POST":
        action = str(body.get("action") or "").strip()
        try:
            if action == "decide":
                return 200, raffle.decide(int(body.get("user_id") or 0),
                                          str(body.get("verdict") or ""))
            if action == "conf":
                return 200, {"conf": raffle.set_conf(body.get("conf") or {})}
            if action == "open":
                # Открыть раздел всем — тот самый переключатель, ради
                # которого весь раздел и собирался невидимым.
                appconf.set_flag("raffle_on", bool(body.get("on")))
                return 200, {"on": appconf.get("raffle_on")}
        except raffle.Refused as e:
            return 400, {"error": str(e)}
        return 400, {"error": "Неизвестное действие"}

    return 404, {"error": "Нет такого маршрута"}


def _moderation(path: str, method: str, body: dict, uid: int, me: dict):
    """Очередь анонимных постов: одобрить или отклонить."""
    if not analytics.can(me, "posts_moderate"):
        return 403, {"error": "Нет права одобрять посты"}

    if path == "/api/admin/moderation" and method == "GET":
        return 200, {"posts": posts.pending(uid)}

    m = MOD_PATH.match(path)
    if m and method == "POST":
        post_id, what = int(m.group(1)), m.group(2)
        post = posts.one(post_id, uid, force=True, can_see_authors=True)
        if not post:
            return 404, {"error": "Пост не найден"}
        posts.set_status(post_id, "published" if what == "approve" else "rejected")
        return 200, {"ok": True, "status": "published" if what == "approve"
                     else "rejected"}

    return 404, {"error": "Нет такого маршрута"}


def _admin(path: str, method: str, query: dict, body: dict, uid: int, me: dict):
    # Модерация — единственная часть админки, доступная без права на
    # статистику: одобрять посты и смотреть, кто чем пользуется, — разные
    # занятия, и выдаются они порознь.
    if path.startswith("/api/admin/posts") or path == "/api/admin/moderation":
        return _moderation(path, method, body, uid, me)

    if not analytics.can(me, "stats"):
        return 403, {"error": "Нет доступа"}

    if path == "/api/admin/oops":
        # Смотреть поломки может тот, кому открыта статистика: это не
        # данные людей, а состояние приложения.
        if not analytics.can(me, "stats"):
            return 403, {"error": "Нужно право видеть статистику"}
        if method == "POST":
            return 200, {"gone": oops.forget(int(body.get("id") or 0))}
        return 200, {"errors": oops.recent(), "totals": oops.totals()}

    if path == "/api/admin/raffle":
        return _admin_raffle(path, method, query, body, me)

    if path == "/api/admin/stats" and method == "GET":
        days = min(60, max(7, int(query.get("days", ["14"])[0] or 14)))
        out = analytics.overview(days)
        out["feed"] = posts.stats()
        out["help"] = help_board.stats()
        out["hours"] = analytics.by_hours(days)
        out["weekdays"] = analytics.by_weekday()
        # Сколько человек сидит на запасном входе. Число само по себе
        # диагноз: пока оно единичное — у людей всё открывается, а если
        # поползло вверх, значит прямой путь до нас портится, и об этом
        # надо знать раньше, чем придут жаловаться.
        out["mirror_users"] = storage.mirror_users()
        out["orioks"] = orioks_watch.stats()
        return 200, out

    if path == "/api/admin/settings":
        if method == "GET":
            return 200, {"flags": appconf.described()}
        if method == "POST":
            if not me["is_admin"]:
                return 403, {"error": "Настройки меняет только полный админ"}
            key = str(body.get("key") or "")
            if key == orioks_access.FLAG and uid not in admin_ids():
                return 403, {"error": "Открыть «Учёбу» всем может только владелец"}
            try:
                appconf.set_flag(key, bool(body.get("value")))
            except KeyError:
                return 400, {"error": "Неизвестная настройка"}
            return 200, {"ok": True, "flags": appconf.described()}

    if path == "/api/admin/orioks-web" and method == "GET":
        # Как устроена форма входа веб-версии: имена полей и адрес
        # отправки. Пароль для этого не нужен.
        try:
            return 200, orioks_web.login_form()
        except orioks_web.WebError as e:
            return 200, {"error": str(e)}

    if path == "/api/admin/orioks-web-dump" and method == "GET":
        # Что лежит в личном кабинете: нужно один раз, чтобы понять, на
        # какой странице живёт текст задания. Ходим ТОЛЬКО под своей
        # сессией — сессия владельца открывает кабинет владельца, чужие
        # кабинеты сюда не попадают ни при каких правах.
        cookie = orioks.cookie_of(me["id"])
        if not cookie:
            return 200, {"error": "Сессия веб-версии не сохранена — "
                                  "переподключи ОРИОКС в разделе «Учёба»"}
        page = (query.get("page", [""])[0] or "").strip()
        try:
            if query.get("try"):
                # Проверка догадок разом: какой из адресов вообще
                # отвечает под нашей сессией.
                out = {}
                for guess in (query.get("try", [""])[0] or "").split(","):
                    guess = guess.strip()
                    if not guess.startswith("/"):
                        continue
                    try:
                        html = orioks_web.get_page(cookie, guess)
                        out[guess] = {"ok": True,
                                      "title": orioks_web._title(html),
                                      "строк": len(orioks_web.re.findall(
                                          r"(?i)<tr[\s>]", html))}
                    except orioks_web.WebError as e:
                        out[guess] = {"ok": False, "ошибка": str(e)}
                return 200, out
            find = (query.get("find", [""])[0] or "").strip()
            if find:
                return 200, orioks_web.find_in(
                    cookie, page or "/", find)
            if query.get("form"):
                # Поля фильтра: пустая таблица — это либо «данных нет»,
                # либо «фильтр их прячет», и различить можно только так.
                return 200, orioks_web.form_fields(
                    cookie, page or "/student/homework/list")
            if query.get("urls"):
                # Куда ходит сам кабинет: адреса источников данных лежат
                # в его скриптах, а не в разметке.
                return 200, orioks_web.endpoints(
                    cookie, page or orioks_web.STUDY_PATH)
            if query.get("study"):
                # Сводка по данным учёбы: что из полей веб-версии
                # заполнено на живом аккаунте, а что пустое всегда.
                return 200, orioks_web.study_report(
                    orioks_web.study_json(cookie))
            if page:
                # Одна конкретная страница целиком: обход по ссылкам
                # показывает, что раздел есть, а разбирать приходится
                # уже его содержимое.
                if not page.startswith("/"):
                    return 400, {"error": "Адрес должен начинаться с /"}
                html = orioks_web.get_page(cookie, page)
                return 200, {"href": page, "title": orioks_web._title(html),
                             "text": orioks_web.text_of(html)[:6000],
                             "links": [{"href": h, "text": t}
                                       for h, t in orioks_web._links(html)[:80]]}
            return 200, orioks_web.explore(cookie)
        except orioks_web.WebError as e:
            return 200, {"error": str(e)}

    if path == "/api/admin/orioks-watch" and method == "GET":
        # Сторож объявлений вживую: что он видит и что бы отправил.
        # Нужно потому, что иначе проверить его можно только подождав
        # полтора часа и понадеявшись, что преподаватель как раз написал.
        # Ходим ТОЛЬКО под своей сессией — как и вся разведка ОРИОКС.
        if query.get("demo"):
            # «Покажи, как это выглядит»: собираем сообщение из того, что
            # уже известно, и отправляем. Память при этом не трогаем —
            # иначе показ обернулся бы повтором настоящей рассылки.
            shown = orioks.announcements(me["id"])[:1]
            parts = orioks_watch.messages(shown) if shown else []
            for part in parts:
                notify.to_user(me["id"], part)
            return 200, {"demo": True, "sent": bool(parts),
                         "preview": "\n\n".join(parts)}

        send = bool(query.get("send"))
        known = len(orioks_watch.seen_ids(me["id"]))
        fresh = orioks_watch.check_user(me["id"], send=send)
        grades = orioks_watch.check_grades(me["id"], send=send)
        return 200, {
            "grades_fresh": [{"discipline": g["discipline"], "name": g["name"],
                              "fixed": g["fixed"]} for g in grades],
            "known_before": known,
            "notify": orioks_watch.notify_on(me["id"]),
            "daytime": orioks_watch.daytime(),
            "watchers": len(orioks_watch.watchers()),
            "sent": send and bool(fresh),
            "fresh": [{"discipline": n.get("discipline"),
                       "title": n.get("title"),
                       "date": n.get("date")} for n in fresh],
            "preview": "\n\n".join(orioks_watch.messages(fresh)) if fresh else "",
        }

    if path == "/api/admin/day-preview" and method == "GET":
        # Что бот показывает на самом деле. Проверить рендер иначе можно
        # только написав боту и посмотрев глазами — а половина правок
        # расписания (окна, значки, подгруппы) видна как раз в тексте
        # карточки, и увидеть её со стороны было нечем.
        group = (query.get("group", [""])[0] or "").strip()
        if not group:
            return 400, {"error": "Нужна группа: ?group=ПИН-31"}

        if query.get("morning"):
            # Утренняя карточка — та самая, что придёт в 7:30. С «send»
            # она ещё и отправляется: посмотреть на неё в Telegram
            # полезнее, чем читать разметку.
            # Адрес приложения нужен кнопке «Открыть расписание»: без
            # него предпросмотр показывал карточку без половины кнопок.
            made = morning.card(group, me["id"],
                                webapp_url=webapp_watch.app_url())
            if not made:
                return 200, {"morning": True, "empty": True,
                             "why": "сегодня выходной или пар нет"}
            html, text = made
            sent = False
            if query.get("send"):
                sent = notify.rich_to_user(me["id"], html)
                if not sent:
                    sent = notify.to_user(me["id"], text)
            return 200, {"morning": True, "sent": sent,
                         "rich": html, "text": text}
        week = max(0, min(3, int(query.get("week", ["0"])[0] or 0)))
        day = max(1, min(6, int(query.get("day", ["1"])[0] or 1)))
        try:
            sched = schedule.fetch_schedule(group)
        except Exception as e:                          # noqa: BLE001
            return 200, {"error": f"{type(e).__name__}: {e}"}
        slots = schedule.slots_of(sched, week, day)
        return 200, {
            "group": group, "week": week, "day": day,
            "semestr": sched.get("semestr", ""),
            "pairs": len(slots),
            "gaps": schedule.gaps_of(slots),
            "text": render.schedule_card(group, sched, week, day, week,
                                         custom=False),
            "rich": rich.day_html(group, sched, week, day, week,
                                  custom=False, buttons=False),
        }

    if path == "/api/admin/orioks-schedule" and method == "GET":
        # Разделы расписания в API ОРИОКС (время пар, текущая неделя) —
        # как их видит мобильное приложение ОРИОКС. Только чтение, только
        # /schedule…, только владельцу и под его же токеном.
        if uid not in admin_ids():
            return 404, {"error": "Нет такого маршрута"}
        sub = (query.get("path", ["/schedule/timetable"])[0] or "").strip()
        if not sub.startswith("/schedule"):
            return 400, {"error": "Только /schedule…"}
        token = orioks.token_of(uid)
        if not token:
            return 400, {"error": "ОРИОКС не подключён"}
        try:
            return 200, {"path": sub, "data": orioks._with_token(sub, token)}
        except orioks.OrioksError as e:
            return 200, {"path": sub, "error": str(e)}

    if path == "/api/admin/orioks-probe" and method == "GET":
        # Видит ли наш сервер ОРИОКС вообще: с адресов вне России он
        # рвёт TLS, и проверить это можно только оттуда, где живёт бот.
        return 200, {"probe": orioks.probe(),
                     "linked": orioks.linked_count()}

    if path == "/api/admin/days" and method == "GET":
        days = min(90, max(7, int(query.get("days", ["30"])[0] or 30)))
        return 200, {"days": analytics.days_list(days)}

    if path == "/api/admin/day" and method == "GET":
        date = (query.get("date", [""])[0] or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            return 400, {"error": "Нужна дата вида 2026-09-07"}
        return 200, analytics.day_detail(date)

    if path == "/api/admin/users" and method == "GET":
        return 200, analytics.users_page(
            q=(query.get("q", [""])[0] or "").strip(),
            limit=int(query.get("limit", ["50"])[0] or 50),
            offset=int(query.get("offset", ["0"])[0] or 0))

    if path == "/api/admin/perms" and method == "GET":
        return 200, {"perms": [{"id": p, "label": t} for p, t in analytics.PERMS],
                     "roles": list(analytics.ROLES)}

    m = USER_PATH.match(path)
    if m:
        target = int(m.group(1))
        tail = m.group(2)

        if tail is None and method == "GET":
            card = analytics.user_card(target)
            if not card:
                return 404, {"error": "Такого пользователя нет"}
            card["access"] = analytics.identity(target, admin_ids())
            return 200, card

        if tail == "/role" and method == "POST":
            # Роли раздаёт только полный админ: право «блокировать» не должно
            # превращаться в способ выписать себе все остальные.
            if not me["is_admin"]:
                return 403, {"error": "Роли меняет только полный админ"}
            if target in admin_ids():
                return 403, {"error": "Владельца из ADMIN_IDS менять нельзя"}
            role = str(body.get("role") or "none")
            if role not in analytics.ROLES:
                return 400, {"error": "Неизвестная роль"}
            sections = [str(s) for s in (body.get("sections") or [])]
            if uid not in admin_ids():
                # Доступ к «Учёбе» выдаёт и снимает только владелец. Чужое
                # сохранение роли не должно ни выдать его, ни молча стереть.
                had = orioks_access.SECTION in analytics.identity(
                    target, admin_ids())["granted_sections"]
                sections = [s for s in sections if s != orioks_access.SECTION]
                if had:
                    sections.append(orioks_access.SECTION)
            analytics.set_role(target, role, body.get("perms") or [], sections)
            return 200, {"ok": True, "access": analytics.identity(target, admin_ids())}

        if tail == "/block" and method == "POST":
            if not analytics.can(me, "users_block"):
                return 403, {"error": "Нет права блокировать"}
            if target in admin_ids():
                return 403, {"error": "Владельца из ADMIN_IDS блокировать нельзя"}
            if target == uid:
                return 400, {"error": "Себя заблокировать нельзя"}
            analytics.set_blocked(target, bool(body.get("blocked")))
            return 200, {"ok": True, "blocked": bool(body.get("blocked"))}

    return 404, {"error": "Нет такого маршрута"}


# ─────────────────────────── сервер ───────────────────────────

# Откуда раздаётся приложение и что из него можно отдавать наружу.
SITE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC_DIRS = {"css", "js", "fonts", "img", "data"}
PUBLIC_FILES = {"index.html", "webapp.version", "favicon.ico", "sw.js"}

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
    ".version": "text/plain; charset=utf-8",
}


def static_file(path: str):
    """
    Что отдать по этому адресу: (имя, содержимое, тип) или None.

    Наружу уходит только то, что и так публично: разметка, стили,
    скрипты, шрифты, картинки, собранные данные. Всё прочее — None,
    даже если такой файл в репозитории есть. Отдельной функцией, чтобы
    проверки могли дёрнуть её без поднятия сервера.
    """
    rel = path.lstrip("/") or "index.html"
    top = rel.split("/", 1)[0]
    if top not in PUBLIC_DIRS and rel not in PUBLIC_FILES:
        return None

    full = os.path.normpath(os.path.join(SITE_ROOT, rel.replace("/", os.sep)))
    # Выход за пределы каталога — единственное, чего здесь можно добиться
    # подбором адреса; закрываем прямой проверкой.
    if not full.startswith(SITE_ROOT + os.sep) or not os.path.isfile(full):
        return None
    try:
        blob = open(full, "rb").read()
    except OSError:
        return None
    mime = MIME.get(os.path.splitext(full)[1].lower(),
                    "application/octet-stream")
    return rel, blob, mime


@functools.lru_cache(maxsize=48)
def _squeezed(blob: bytes) -> bytes:
    """Сжатие раздаваемого файла — один раз, а не на каждое открытие."""
    return gzip.compress(blob, 6)


class Handler(BaseHTTPRequestHandler):
    server_version = "miet-api"
    protocol_version = "HTTP/1.1"

    def _send(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        encoding = None
        # Лента с тремя десятками постов — это полсотни килобайт текста,
        # который жмётся впятеро. На мобильной сети разница заметнее, чем
        # доли миллисекунды на сжатие. Мелочь трогать незачем.
        if len(raw) > 1400 and "gzip" in self.headers.get("Accept-Encoding", ""):
            raw = gzip.compress(raw, 6)
            encoding = "gzip"
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if encoding:
            self.send_header("Content-Encoding", encoding)
            # Иначе промежуточный кеш может отдать сжатый ответ клиенту,
            # который про gzip не просил.
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(raw)))
        self._cors()
        self.end_headers()
        self.wfile.write(raw)

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", ALLOW_ORIGIN)
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Init-Data")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")

    def do_OPTIONS(self) -> None:
        # Предварительный запрос браузера. Без него мини-апп с github.io не
        # смог бы прислать собственный заголовок X-Init-Data.
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path.startswith("/media/"):
            return self._media(url.path[len("/media/"):])
        if not url.path.startswith("/api/"):
            return self._static(url.path)
        self._run("GET")

    def _static(self, path: str) -> None:
        """
        Раздача самого мини-приложения.

        Приложение живёт на GitHub Pages, и это удобно ровно до тех пор,
        пока Pages доступен. У части операторов соединение к github.io
        рвётся (`ERR_CONNECTION_CLOSED`), и человек видит не приложение,
        а ошибку загрузки. Сервер бота при этом отвечает — через него же
        идут лента, ОРИОКС и расписание, — поэтому он и раздаёт статику:
        одна точка отказа вместо двух.

        Файлы берутся из репозитория рядом с кодом. Наружу отдаётся
        только то, что и так публично: разметка, стили, скрипты, шрифты,
        картинки, собранные данные. Всё прочее — 404, даже если такой
        файл существует.
        """
        found = static_file(path)
        if not found:
            return self._send(404, {"error": "Нет такого файла"})
        rel, blob, mime = found
        encoding = None
        if (len(blob) > 1400 and mime.split("/")[0] in ("text", "application")
                and "gzip" in self.headers.get("Accept-Encoding", "")):
            blob = _squeezed(blob)
            encoding = "gzip"

        self.send_response(200)
        self.send_header("Content-Type", mime)
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(blob)))
        # Адреса файлов несут метку выкладки (?v=…), кроме самой
        # страницы: её держим свежей, иначе новая сборка не доедет.
        fresh = rel in ("index.html", "sw.js")
        self.send_header("Cache-Control", "no-cache" if fresh
                         else "public, max-age=604800")
        self._cors()
        self.end_headers()
        self.wfile.write(blob)

    def _media(self, name: str) -> None:
        """
        Раздача картинок постов.

        Единственное место без проверки подписи, и по необходимости: в
        `<img src>` свой заголовок не поставить, а тащить картинки через
        JavaScript ради этого — значит остаться без ленивой загрузки и
        браузерного кеша. Защита здесь — неугадываемое имя: 32 знака
        хеша содержимого. Прямая ссылка на картинку закрытого поста
        утекает только вместе с самой картинкой, текст и опрос остаются
        за проверкой прав.
        """
        blob, mime = mediastore.read(name)
        if blob is None:
            self._send(404, {"error": "Файл не найден"})
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(blob)))
        # Имя — хеш содержимого, значит файл по этому адресу не меняется
        # никогда: кешируем надолго и не дёргаем сервер при каждом заходе.
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self._cors()
        self.end_headers()
        self.wfile.write(blob)

    def do_POST(self) -> None:
        self._run("POST")

    def _run(self, method: str) -> None:
        url = urlparse(self.path)
        body = {}
        if method == "POST":
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            cap = MAX_BODY_UPLOAD if url.path in UPLOAD_PATHS else MAX_BODY
            if length > cap:
                # Тело осталось непрочитанным: в живом соединении оно
                # сошло бы за начало следующего запроса.
                self.close_connection = True
                self._send(413, {"error": "Слишком большой запрос"})
                return
            if length:
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self._send(400, {"error": "Тело запроса не разобрано"})
                    return
            if not isinstance(body, dict):
                body = {}
        try:
            status, payload = handle(method, url.path, parse_qs(url.query), body,
                                     self.headers.get("X-Init-Data", ""))
        except Exception:
            # Падение одного запроса не должно ронять поток сервера, иначе
            # вместе с админкой замолчит и приём событий.
            log.exception("ошибка обработки %s %s", method, url.path)
            status, payload = 500, {"error": "Внутренняя ошибка"}
        if url.path == "/api/health":
            # Каким входом дошёл этот запрос — проверка зеркала снаружи.
            payload = {**payload, "via": "mirror" if self.headers.get("CF-Worker") else "direct"}
        elif status == 200 and url.path.startswith("/api/"):
            try:
                learn_route(self.headers, self.headers.get("X-Init-Data", ""))
            except Exception:                           # noqa: BLE001
                log.exception("вход по запросу не подобрался")
        self._send(status, payload)

    def log_message(self, fmt, *args) -> None:
        # Стандартный лог пишет строку на каждый запрос в stderr и забивает
        # панель Amvera. Ошибки и так видно по ответам.
        pass


def serve_in_background() -> threading.Thread | None:
    """Поднимает сервер отдельным потоком. Ошибка старта бота не валит."""
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError as e:
        log.warning("API не поднялся на порту %s: %s — админка и статистика "
                    "работать не будут", PORT, e)
        return None
    t = threading.Thread(target=srv.serve_forever, name="api", daemon=True)
    t.start()
    log.info("API слушает порт %s", PORT)
    return t
