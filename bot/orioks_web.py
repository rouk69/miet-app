# -*- coding: utf-8 -*-
"""
Веб-версия ОРИОКС: то, чего нет в официальном API.

Студенческое API отдаёт у мероприятия ровно пять полей — alias, name,
type, week, max_grade. Ни текста задания, ни файлов, ни комментария
преподавателя там нет, и соседних разделов с ними тоже (проверено: все
404). А в веб-версии это есть, потому что студент их там читает.

**Пароль здесь не сохраняется никогда.** Он живёт в памяти ровно на
время входа, обменивается на cookie сессии, и дальше работа идёт с ней.
Сессию человек может убить, выйдя из ОРИОКС, и она протухает сама.

Это компромисс, и называть его надо честно: cookie сессии — это доступ к
личному кабинету, пусть и временный. Поэтому раздел включается только по
явному действию человека, а отключение стирает сессию немедленно.
"""
from __future__ import annotations

import http.cookiejar
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("miet.orioks.web")

BASE = "https://orioks.miet.ru"
TIMEOUT = 25

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")


class WebError(Exception):
    """Ошибка, которую можно показать человеку."""


class SessionExpired(WebError):
    """
    Сессия больше не принимается — нужен новый вход.

    Отдельно от прочих ошибок намеренно: «ОРИОКС не отвечает» проходит
    само, а стирать из-за него сохранённый доступ значит просить
    человека вводить пароль всякий раз, когда у института учения.
    """


def _opener():
    """
    Свой обработчик cookie на каждый вход: общий держал бы чужие сессии
    в одной банке, а это ровно тот случай, когда путаница недопустима.
    Прокси обходим — на машине автора он заворачивает такие адреса.
    """
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        urllib.request.ProxyHandler({})), jar


def _get(opener, path: str) -> str:
    url = path if path.startswith("http") else BASE + path
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with opener.open(req, timeout=TIMEOUT) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise WebError(f"ОРИОКС ответил {e.code} на {path}")
    except Exception as e:                              # noqa: BLE001
        raise WebError(f"ОРИОКС недоступен ({type(e).__name__})")


def login_form() -> dict:
    """
    Как устроена форма входа: куда отправлять и какие поля заполнять.

    Разведка без пароля — нужна, чтобы не гадать имена полей: у разных
    версий ОРИОКС они назывались по-разному.
    """
    opener, _ = _opener()
    html = _get(opener, "/")
    forms = re.findall(r"<form[^>]*>[\s\S]*?</form>", html, re.I)
    out = []
    for f in forms[:4]:
        action = re.search(r'action=["\']([^"\']*)["\']', f, re.I)
        method = re.search(r'method=["\']([^"\']*)["\']', f, re.I)
        fields = re.findall(r'<input[^>]*name=["\']([^"\']+)["\']', f, re.I)
        types = re.findall(r'<input[^>]*type=["\']([^"\']+)["\']', f, re.I)
        out.append({
            "action": action.group(1) if action else "",
            "method": (method.group(1) if method else "GET").upper(),
            "fields": fields,
            "types": types,
        })
    title = re.search(r"<title>(.*?)</title>", html, re.S)
    return {
        "title": re.sub(r"\s+", " ", title.group(1)).strip() if title else "",
        "forms": out,
        "length": len(html),
    }


# ─────────────────────────── вход ───────────────────────────

LOGIN_PATH = "/user/login"

# Разведано на живом сайте: форма Yii2 с CSRF-токеном в скрытом поле.
FIELD_LOGIN = "LoginForm[login]"
FIELD_PASSWORD = "LoginForm[password]"
FIELD_CSRF = "_csrf"


def _csrf_of(html: str) -> str:
    """
    Токен из скрытого поля. Порядок атрибутов у Yii2 не закреплён,
    поэтому смотрим оба: и name раньше value, и наоборот.
    """
    for pat in (r"name=[\"']_csrf[\"'][^>]*value=[\"']([^\"']+)[\"']",
                r"value=[\"']([^\"']+)[\"'][^>]*name=[\"']_csrf[\"']"):
        m = re.search(pat, html, re.I)
        if m:
            return m.group(1)
    return ""


def sign_in(login: str, password: str):
    """
    Входит в веб-версию и возвращает opener с живой сессией.

    Пароль не возвращается и никуда не записывается: он нужен ровно на
    один POST и после него остаётся только cookie.
    """
    opener, jar = _opener()
    page = _get(opener, LOGIN_PATH)
    csrf = _csrf_of(page)
    if not csrf:
        raise WebError("Не нашёл форму входа — ОРИОКС изменил страницу")

    data = urllib.parse.urlencode({
        FIELD_CSRF: csrf,
        FIELD_LOGIN: login,
        FIELD_PASSWORD: password,
        "LoginForm[rememberMe]": "1",
    }).encode("utf-8")
    req = urllib.request.Request(
        BASE + LOGIN_PATH, data=data,
        headers={"User-Agent": UA, "Referer": BASE + LOGIN_PATH,
                 "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with opener.open(req, timeout=TIMEOUT) as r:
            body = r.read().decode("utf-8", "replace")
            final = r.geturl()
    except urllib.error.HTTPError as e:
        raise WebError(f"ОРИОКС ответил {e.code} при входе")
    except Exception as e:                              # noqa: BLE001
        raise WebError(f"ОРИОКС недоступен ({type(e).__name__})")

    # Признак неудачи — снова форма входа: Yii2 отвечает на неверный
    # пароль той же страницей с сообщением, а не кодом ошибки.
    if FIELD_PASSWORD in body or "/user/login" in final:
        note = re.search(r'class="help-block[^"]*">([^<]+)<', body)
        raise WebError(note.group(1).strip() if note
                       else "ОРИОКС не принял логин или пароль")
    return opener, jar, final


def site_map(opener) -> dict:
    """
    Куда ведут ссылки из меню после входа: нужно, чтобы найти раздел с
    домашними заданиями, а не гадать его адрес.
    """
    html = _get(opener, "/")
    links = {}
    for href, text in re.findall(
            r"<a[^>]*href=[\"']([^\"'#]+)[\"'][^>]*>([\s\S]{0,80}?)</a>",
            html, re.I):
        label = re.sub(r"<[^>]+>", " ", text)
        label = re.sub(r"\s+", " ", label).strip()
        if not label or href.startswith("http") and BASE not in href:
            continue
        links.setdefault(href, label)
    title = re.search(r"<title>(.*?)</title>", html, re.S)
    return {
        "title": re.sub(r"\s+", " ", title.group(1)).strip() if title else "",
        "links": [{"href": h, "text": t} for h, t in list(links.items())[:60]],
    }


# ──────────────────────── сессия отдельно от пароля ────────────────────────

def cookie_of(jar) -> str:
    """Печенье одной строкой — в таком виде его и хранит бот."""
    return "; ".join(c.name + "=" + c.value for c in jar)


def sign_in_cookie(login: str, password: str) -> str:
    """
    Пароль на входе, cookie на выходе. Дальше пароль не нужен вовсе —
    ради этого всё и затевалось.
    """
    _, jar, _ = sign_in(login, password)
    cookie = cookie_of(jar)
    if not cookie:
        raise WebError("ОРИОКС не выдал сессию")
    return cookie


def get_page(cookie: str, path: str, ajax: bool = False) -> str:
    """Страница из-под сохранённой сессии."""
    url = path if path.startswith("http") else BASE + path
    # Referer обязателен не всегда, но некоторые разделы ОРИОКС без него
    # отвечают 403: он считает переход «не со своей страницы» чужим.
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Cookie": cookie, "Referer": BASE + "/",
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9",
        "X-Requested-With": "XMLHttpRequest" if ajax else "",
    })
    for name, value in list(req.headers.items()):
        if not value:
            del req.headers[name]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=TIMEOUT) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise WebError("ОРИОКС ответил " + str(e.code) + " на " + path)
    except Exception as e:                              # noqa: BLE001
        raise WebError("ОРИОКС недоступен (" + type(e).__name__ + ")")


def alive(cookie: str) -> bool:
    """Жива ли сессия: протухшая возвращает страницу входа."""
    try:
        return FIELD_PASSWORD not in get_page(cookie, "/")
    except WebError:
        return False


def text_of(html: str) -> str:
    """Голый текст страницы без скриптов и разметки."""
    html = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?is)<br\s*/?>|</(p|div|tr|li|h[1-6])>", "\n", html)
    html = re.sub(r"(?s)<[^>]+>", " ", html)
    html = (html.replace("&nbsp;", " ").replace("&amp;", "&")
                .replace("&quot;", '"').replace("&lt;", "<")
                .replace("&gt;", ">").replace("&#039;", "'"))
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in html.split("\n")]
    return "\n".join(ln for ln in lines if ln)


# Что искать в подписях ссылок: разделы, где вообще могут лежать задания.
INTERESTING = ("задан", "журнал", "дисципл", "учеб", "успева", "контрол",
               "работ", "материал", "курс")


def explore(cookie: str, limit: int = 8) -> dict:
    """
    Обход личного кабинета: какие разделы есть и что в них написано.

    Нужен один раз — чтобы понять, где именно лежит текст домашнего
    задания, вместо угадывания адресов вслепую.
    """
    root = get_page(cookie, "/")
    pages = [{"href": "/", "title": _title(root),
              "text": text_of(root)[:1200]}]

    seen = {"/"}
    for href, label in _links(root):
        if len(pages) > limit:
            break
        low = label.lower()
        if href in seen or not any(w in low for w in INTERESTING):
            continue
        seen.add(href)
        try:
            html = get_page(cookie, href)
        except WebError as e:
            pages.append({"href": href, "title": label, "error": str(e)})
            continue
        pages.append({"href": href, "label": label, "title": _title(html),
                      "text": text_of(html)[:1500]})
    return {"pages": pages}


STUDY_PATH = "/student/student"


def study_json(cookie: str) -> dict:
    """
    Данные учёбы из веб-версии — те же дисциплины, но целиком.

    Страница отдаёт их одним куском JSON прямо в разметке: так её
    рисует Angular. Полей там заметно больше, чем в студенческом API:
    сроки сдачи (date_start, date_end), настройки мероприятия,
    прикреплённые ресурсы (irs) и попытки сдачи. Ради них всё и
    затевалось — API отдаёт голые названия.
    """
    html = get_page(cookie, STUDY_PATH)
    raw = _cut_json(html)
    if not raw:
        # Вместо данных пришла форма входа — значит сессия кончилась.
        if FIELD_PASSWORD in html:
            raise SessionExpired("Сессия ОРИОКС кончилась")
        raise WebError("Не нашёл данные учёбы — ОРИОКС изменил страницу")
    try:
        return json.loads(raw)
    except ValueError as e:
        raise WebError("Не разобрал данные учёбы (" + str(e) + ")")


# ──────────────────── объявления преподавателей ────────────────────

# Здесь и лежит то, что студент называет домашним заданием: «Подготовка
# к ЛР №1», «Задание к семинару». Преподаватель пишет это объявлением к
# дисциплине, а не мероприятием, поэтому ни в API, ни в ведомости их
# нет — только на этой странице.
NOTIFY_PATH = "/notification/index"

# Список объявлений самой дисциплины (/student/news/index?discipline_id=)
# закрыт: ОРИОКС отвечает 403 даже своему студенту. Поэтому идём тем же
# путём, что и человек, — через страницу уведомлений.
NEWS_VIEW = "/student/news/view"


NEWS_INDEX = "/student/news/index?discipline_id="


def course_news(cookie: str, data: dict | None = None) -> list:
    """
    Объявления преподавателей по всем дисциплинам студента.

    Это и есть «домашнее задание к следующему занятию»: преподаватель
    пишет его объявлением к дисциплине. Страница уведомлений для этого
    не годится — там висят только непрочитанные, и объявление исчезает
    оттуда, стоит его один раз открыть.
    """
    data = data if data is not None else study_json(cookie)
    out = []
    for dis in data.get("dises", []):
        dis_id = dis.get("id")
        if not dis_id:
            continue
        try:
            html = get_page(cookie, NEWS_INDEX + str(dis_id))
        except WebError as e:
            # Часть дисциплин ОРИОКС закрывает даже своему студенту —
            # молча пропускаем, иначе одна закрытая рушила бы весь
            # список.
            log.info("объявления дисциплины %s недоступны: %s", dis_id, e)
            continue
        out.extend(_news_blocks(html, dis.get("name") or ""))
    out.sort(key=_when, reverse=True)
    return out


# Объявления на странице дисциплины идут подряд, каждое начинается
# ссылкой на само себя. Таблицы там нет — резать приходится по этим
# ссылкам, беря всё до следующей.
NEWS_LINK = r"<a[^>]*href=[\"']([^\"']*news/view\?id=\d+)[\"'][^>]*>(.*?)</a>"


def _news_blocks(html: str, discipline: str) -> list:
    marks = list(re.finditer(NEWS_LINK, html, re.I | re.S))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(html)
        block = html[m.end():end]
        href = m.group(1).replace("&amp;", "&")
        date = re.search(r"Дата публикации:\s*([\d.]{8,10}(?:\s+[\d:]{4,5})?)",
                         block)

        # Текст — то, что между датой и подписью автора. Подпись ищем
        # ПОСЛЕДНЮЮ: «Автор: Толстой» бывает и в самом задании, и по
        # первой оно обрывалось бы на полуслове.
        body = block
        if date:
            body = body[date.end():]
        author = None
        for author in re.finditer(r"Автор:\s*(?:<[^>]*>\s*)*([^<]{2,60})", body):
            pass
        body = (body[:author.start()] if author
                else body.split("Комментариев:")[0])
        text = text_of(body)

        out.append({
            "id": _news_id(href),
            "href": href if href.startswith("/") else "/" + href,
            "date": date.group(1).strip() if date else "",
            "title": _plain(m.group(2)) or "Объявление",
            "author": author.group(1).strip() if author else "",
            "preview": text[:400],      # карточке в приложении хватает
            "text": text,               # а в личку уходит всё
            "discipline": discipline,
            "course": True,
        })
    return out


def _when(item: dict):
    """
    Ключ сортировки: дата вида 03.09.2026 15:05 задом наперёд.

    Строкой такие даты сравнивать нельзя — «09.09» окажется старше
    «10.08», а разбирать их в datetime ради сортировки списка из
    десятка записей незачем.
    """
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})(?:\s+(\d{2}):(\d{2}))?",
                 item.get("date") or "")
    if not m:
        return ""
    d, mo, y, hh, mm = m.groups()
    return f"{y}{mo}{d}{hh or '00'}{mm or '00'}"


def announcements(cookie: str, limit: int = 40) -> list:
    """
    Объявления, пришедшие студенту: заголовок, дата и куда смотреть.

    Текст каждого не тянем — их бывает много, а нужен обычно один.
    Открывается он отдельно, по news_item().
    """
    html = get_page(cookie, NOTIFY_PATH)
    out, seen = [], set()
    for row in re.findall(r"(?is)<tr[^>]*>(.*?)</tr>", html):
        cells = re.findall(r"(?is)<td[^>]*>(.*?)</td>", row)
        if not cells:
            continue
        date = _plain(cells[0])
        link = re.search(r"href=[\"']([^\"']*(?:news/view|view-news)[^\"']*)",
                         row, re.I)
        if not link:
            continue
        href = link.group(1).replace("&amp;", "&")
        if not href.startswith("/"):
            href = "/" + href
        title = ""
        for cell in cells[1:]:
            text = _plain(cell)
            # «Новость» — это подпись вида объявления, а не заголовок:
            # настоящее название лежит в соседней ячейке.
            if text and text != "Новость" and len(text) > len(title):
                title = text
        if not title or href in seen:
            continue
        seen.add(href)
        out.append({
            "id": _news_id(href),
            "href": href,
            "date": date,
            "title": title,
            # Объявление дисциплины — от преподавателя, остальное —
            # общие новости института; в списке дел они не равны.
            "course": "news/view" in href,
        })
        if len(out) >= limit:
            break
    return out


def _news_id(href: str) -> str:
    m = re.search(r"(?:id=|view-news/)(\d+)", href)
    return m.group(1) if m else ""


def _plain(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", html)).strip()


def news_item(cookie: str, href: str) -> dict:
    """
    Одно объявление целиком: дисциплина, автор, дата и текст.

    Текст берём после строки с датой публикации — до неё идёт шапка
    сайта, после начинается сам разговор преподавателя со студентами.
    """
    if not href.startswith("/") or ".." in href:
        raise WebError("Неверный адрес объявления")
    html = get_page(cookie, href)
    if FIELD_PASSWORD in html:
        raise SessionExpired("Сессия ОРИОКС кончилась")

    def after(label):
        m = re.search(label + r"\s*:?\s*(?:<[^>]*>\s*)*([^<]{2,140})", html)
        return m.group(1).strip() if m else ""

    # Заголовок объявления — ссылка на само себя внутри h2; в <title>
    # страницы стоит безликое «Новость».
    head = re.search(r"(?is)<h2[^>]*>\s*<a[^>]*news/view[^>]*>(.*?)</a>", html)

    body = html
    # Режем вместе с закрывающим тегом, иначе текст начинается с «/div>».
    cut = re.search(r"Дата публикации[^<]*<[^>]*>", body)
    if cut:
        body = body[cut.end():]
    # Ниже текста висит модальное окно «Инструкции» — оно к объявлению
    # отношения не имеет и в тексте выглядит обрывком.
    for tail in ("&times;", "Инструкция к разделу"):
        if tail in body:
            body = body.split(tail)[0]

    when = re.search(r"Дата публикации:\s*([\d.]{8,10}(?:\s+[\d:]{4,5})?)", html)
    return {
        "title": _plain(head.group(1)) if head else (_title(html) or "Объявление"),
        "discipline": after("Дисциплина"),
        "author": after("Автор объявления"),
        "date": when.group(1).strip() if when else "",
        "text": text_of(body)[:8000],
    }


def find_in(cookie: str, path: str, needle: str, around: int = 220) -> dict:
    """
    Куски разметки вокруг искомого слова.

    Половина нужного в ОРИОКС спрятана не в ссылках, а в обработчиках и
    атрибутах: кнопка «Отобразить все» ведёт куда-то, но <a> у неё нет.
    Смотреть глазами в разметку — единственный способ это найти.
    """
    html = get_page(cookie, path)
    low, low_needle = html.lower(), needle.lower()
    spots, start = [], 0
    while len(spots) < 12:
        i = low.find(low_needle, start)
        if i < 0:
            break
        chunk = html[max(0, i - around):i + around]
        spots.append(re.sub(r"\s+", " ", chunk).strip())
        start = i + len(needle)
    return {"страница": path, "искали": needle, "нашли": len(spots),
            "куски": spots}


def form_fields(cookie: str, path: str) -> dict:
    """
    Поля формы на странице: имена, значения и что выбрано сейчас.

    Пустая таблица на сайте — это либо «данных нет», либо «фильтр их
    прячет». Различить можно, только прочитав сам фильтр.
    """
    html = get_page(cookie, path)
    inputs = []
    for tag in re.findall(r"<input[^>]*>", html, re.I):
        inputs.append({
            "name": _attr(tag, "name"),
            "type": _attr(tag, "type"),
            "value": _attr(tag, "value")[:60],
        })
    selects = []
    for whole in re.findall(r"(?is)<select[^>]*>.*?</select>", html):
        head = whole[:whole.find(">") + 1]
        options = []
        for opt in re.findall(r"(?is)<option[^>]*>.*?</option>", whole):
            options.append({
                "value": _attr(opt, "value"),
                "selected": "selected" in opt.lower(),
                "text": re.sub(r"\s+", " ",
                               re.sub(r"<[^>]+>", "", opt)).strip()[:60],
            })
        selects.append({"name": _attr(head, "name"), "options": options})
    rows = len(re.findall(r"(?i)<tr[\s>]", html))
    return {"страница": path, "поля": [i for i in inputs if i["name"]],
            "списки": selects, "строк таблицы": rows}


def _attr(tag: str, name: str) -> str:
    m = re.search(name + r"=[\"']([^\"']*)[\"']", tag, re.I)
    return m.group(1) if m else ""


def endpoints(cookie: str, path: str = STUDY_PATH, limit: int = 8) -> dict:
    """
    Какие адреса дёргает сам кабинет.

    Страницы ОРИОКС рисует Angular, и настоящие источники данных лежат
    не в разметке, а в подключённых скриптах. Перебирать адреса наугад
    бессмысленно — дешевле прочитать, куда ходит сам сайт.
    """
    html = get_page(cookie, path)
    scripts = re.findall(r"<script[^>]*src=[\"']([^\"']+)[\"']", html, re.I)
    mine = [s for s in scripts
            if s.startswith("/") or s.startswith(BASE)][:limit]

    found, failed = set(), []
    for src in [None] + mine:
        try:
            body = html if src is None else get_page(cookie, src)
        except WebError as e:
            failed.append({"src": src, "error": str(e)})
            continue
        for m in re.findall(r"[\"'](/[a-z][a-z0-9_\-/{}$.]{3,60})[\"']",
                            body, re.I):
            found.add(m)

    return {
        "страница": path,
        "скриптов": len(mine),
        "не открылись": failed,
        "пути": sorted(p for p in found if _looks_useful(p)),
        "всего путей": len(found),
    }


# Что нас интересует в найденных адресах: учебная часть, а не иконки,
# шрифты и служебные адреса фреймворка.
USEFUL = ("student", "home", "task", "lesson", "journal", "discip", "km",
          "work", "file", "material", "attach", "event", "class")
JUNK = (".css", ".png", ".jpg", ".svg", ".woff", ".ico", ".gif", ".map")


def _looks_useful(path: str) -> bool:
    low = path.lower()
    if any(low.endswith(j) for j in JUNK):
        return False
    return any(w in low for w in USEFUL)


def study_report(data: dict) -> dict:
    """
    Что в данных учёбы реально заполнено.

    Разведка по живому аккаунту: поле, которое всегда пустое, полагаться
    на себя не даёт, сколько бы обещаний ни было в его названии.
    """
    filled, total, samples = {}, 0, {}
    for dis in data.get("dises", []):
        for seg in dis.get("segments", []):
            for km in seg.get("allKms", []):
                total += 1
                for key, value in km.items():
                    if value in (None, "", [], {}, 0):
                        continue
                    filled[key] = filled.get(key, 0) + 1
                    if key in ("settings", "irs", "balls", "date_start",
                               "date_end", "attempt") and key not in samples:
                        samples[key] = {"дисциплина": dis.get("name"),
                                        "мероприятие": km.get("name"),
                                        "значение": value}
    return {
        "дисциплин": len(data.get("dises", [])),
        "мероприятий": total,
        "заполнено": dict(sorted(filled.items(), key=lambda p: -p[1])),
        "примеры": samples,
        "материалы": materials(data),
        "дисциплины": [{"id": d.get("id"), "name": d.get("name")}
                       for d in data.get("dises", [])],
    }


def grades(data: dict) -> list:
    """
    Баллы из веб-версии — то, что человек видит на сайте.

    API ОРИОКС от сайта отстаёт: 24.09.2026 у живого студента сайт
    показывал баллы на четырёх мероприятиях (ЛР.1 и посещаемость по
    информатике, КР по языку, посещаемость по командной работе), а API —
    только на одном. У мероприятия сайта готовый итог `grade.b` (число,
    «-» если не выставлено); запасной путь — сумма `balls`.
    """
    out = []
    for dis in data.get("dises", []):
        for seg in dis.get("segments", []):
            for km in seg.get("allKms", []):
                g = km.get("grade") if isinstance(km.get("grade"), dict) else {}
                ball = g.get("b")
                if not isinstance(ball, (int, float)) or isinstance(ball, bool):
                    try:
                        ball = float(str(ball).replace(",", "."))
                    except ValueError:
                        ball = None
                if ball is None:
                    got = [b.get("ball") for b in km.get("balls") or []
                           if isinstance(b, dict)
                           and isinstance(b.get("ball"), (int, float))]
                    ball = sum(got) if got else None
                if ball is None:
                    continue
                out.append({
                    "discipline": dis.get("name") or "",
                    "sh": (km.get("sh") or "").strip(),
                    "name": (km.get("name") or "").strip(),
                    "week": km.get("week"),
                    "ball": ball,
                    "max": km.get("max_ball"),
                })
    return out


def materials(data: dict) -> list:
    """
    Файлы и ссылки, прикреплённые преподавателем к мероприятию.

    Это и есть то немногое, что веб-версия знает сверх API: методички,
    задания и условия лежат тут в поле irs. Текста задания в ОРИОКС
    нет ни здесь, ни где-либо ещё — есть вложение, которое его несёт.
    """
    out = []
    for dis in data.get("dises", []):
        for seg in dis.get("segments", []):
            for km in seg.get("allKms", []):
                for ir in km.get("irs") or []:
                    if not isinstance(ir, dict) or not ir.get("link"):
                        continue
                    out.append({
                        "discipline": dis.get("name") or "",
                        "event": (km.get("name") or km.get("sh") or "").strip(),
                        "week": km.get("week"),
                        "name": ir.get("name") or "Материал",
                        "kind": ir.get("type") or "",
                        "link": ir.get("link") or "",
                    })
    return out


def _cut_json(html: str) -> str:
    """
    Кусок от «{"dises":» до парной закрывающей скобки.

    Регулярным выражением такое не берётся — вложенность произвольная,
    поэтому считаем скобки, пропуская их внутри строк.
    """
    text = html.replace("&quot;", '"').replace("&#34;", '"')
    start = text.find('{"dises"')
    if start < 0:
        return ""
    depth = 0
    in_str = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return ""


def _title(html: str) -> str:
    m = re.search(r"<title>(.*?)</title>", html, re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def _links(html: str):
    out = []
    for href, text in re.findall(
            r"<a[^>]*href=[\"']([^\"'#]+)[\"'][^>]*>([\s\S]{0,120}?)</a>",
            html, re.I):
        label = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
        if label and (href.startswith("/") or href.startswith(BASE)):
            out.append((href.replace(BASE, "") or "/", label))
    return out
