# -*- coding: utf-8 -*-
"""
Новости с miet.ru: бот сам ходит за ними и кладёт свежие в ленту.

Раньше новости попадали в приложение только через `tools/update.py` —
руками, с пересборкой `data/app.json` и пушем в репозиторий. В облаке так
нельзя: контейнер не коммитит в git, а файлы рядом с кодом стираются при
выкладке. Поэтому свежее берётся здесь и живёт в базе (`posts` с
`kind='news'`), а `data/app.json` остаётся архивом того, что было собрано
на момент сборки. В ленте они лежат вперемешку, по дате.

Разбор — теми же селекторами, что в `tools/harvest.py`: они проверены на
этом сайте. Регулярками по всей странице обойтись не вышло — в текст
новости попадало меню сайта целиком, потому что вёрстка miet.ru щедра на
вложенные блоки.

Свалиться этот модуль не должен ни при каких обстоятельствах: не нашли
новостей — пишем в лог и живём дальше, следующая попытка через несколько
часов. Бот важнее новостей.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from . import media as mediastore
from . import posts

log = logging.getLogger("miet.news")

BASE = "https://www.miet.ru"
LIST_URL = BASE + "/news/"

# Раз в три часа: новости на сайте появляются пару раз в день, чаще
# ходить незачем — это чужой сервер, а не наш.
EVERY = 3 * 60 * 60

# Сколько новостей забираем за один заход. Первый запуск на пустой базе
# наберёт ленту, дальше почти всегда всё уже будет на месте.
BATCH = 12

# Сколько пустых новостей за заход пробуем дочитать заново.
REFILL = BATCH

# Блок с телом новости. Порядок важен: первый подходящий и берём.
# ARTICLE — вёрстка с декабря 2026: в блоке только статья, без меню.
ARTICLE = ".article__body--section"
BODY_SELECTORS = ARTICLE + ", .news-detail, .detail-text, .article-content, .content"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")

NEWS_LINK = re.compile(r"^/news/(\d+)/?$")


def _clean(t: str) -> str:
    return re.sub(r"\s+", " ", t or "").strip()


def _soup(url: str):
    r = requests.get(url, timeout=25, headers={
        "User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9"})
    r.raise_for_status()
    r.encoding = "utf-8"
    return BeautifulSoup(r.text, "html.parser")


def _listing() -> list:
    """Новости со страницы /news/: (внешний id, ссылка, заголовок)."""
    s = _soup(LIST_URL)
    out, seen = [], set()

    # Сначала пробуем разметку списка новостей — в ней заголовок отделён от
    # прочего текста. Если вёрстка переехала, ниже есть запасной путь.
    for it in s.select(".news-card-large, .news-card-small, .news-list__item"):
        a = (it.select_one(".news-list__item-title a")
             or it.select_one('a[href^="/news/"]'))
        if not a:
            continue
        m = NEWS_LINK.match(a.get("href", "").split("?")[0])
        title = _clean(a.get_text())
        if not m or m.group(1) in seen or len(title) < 12:
            continue
        seen.add(m.group(1))
        out.append((m.group(1), urljoin(BASE, a["href"]), title))

    if not out:
        for a in s.select('a[href^="/news/"]'):
            m = NEWS_LINK.match(a.get("href", "").split("?")[0])
            title = _clean(a.get_text())
            if not m or m.group(1) in seen or len(title) < 12:
                continue
            seen.add(m.group(1))
            out.append((m.group(1), urljoin(BASE, a["href"]), title))
        if out:
            log.info("список новостей разобран запасным способом — "
                     "вёрстка miet.ru изменилась")
    return out[:BATCH]


def _article(url: str) -> tuple:
    """Текст новости и картинка к ней. Оба необязательны."""
    try:
        s = _soup(url)
    except Exception as e:
        log.warning("новость %s не открылась: %s", url, e)
        return "", ""

    body = _body(s)
    if body is None:
        # Без тела новости брать <p> со всей страницы нельзя: там меню,
        # футер и списки подразделений — в ленте это выглядит как мусор.
        log.info("у новости %s не нашлось блока с текстом", url)
        return "", _cover(s, only_body=False)

    text = text_of(s)
    if not text:
        log.warning("у новости %s текст не разобрался — вёрстка miet.ru "
                    "изменилась?", url)
    return text, _cover(body)


def _body(s):
    """Самый точный блок с телом: селекторы идут от узкого к широкому.
    select_one со списком взял бы первый ПО СТРАНИЦЕ, то есть обёртку."""
    for sel in BODY_SELECTORS.split(", "):
        found = s.select_one(sel)
        if found is not None and _clean(found.get_text()):
            return found
    return None


def text_of(s) -> str:
    """
    Текст новости. В новой вёрстке блок статьи точный — берём его целиком:
    половина текста там в <div>, подзаголовках и цитатах, а не в <p>.

    В старых и незнакомых блоках рядом может лежать меню, поэтому там
    читаем абзацы, а нет их — строки, без списков и коротких обрывков.
    """
    body = _body(s)
    if body is None:
        return ""
    if s.select_one(ARTICLE) is body:
        body = BeautifulSoup(str(body), "html.parser")
        for junk in body.select("script, style, form, button, figure, h1"):
            junk.decompose()
        for li in body.find_all("li"):
            li.insert(0, "• ")
        for br in body.find_all("br"):
            br.replace_with("\u2028")
        for block in body.find_all(["p", "div", "li", "tr", "blockquote",
                                    "h2", "h3", "h4", "h5"]):
            block.insert_before("\u2028")
            block.insert_after("\u2028")
        # Перенос строки внутри абзаца на странице ничего не значит,
        # поэтому свои границы помечаем другим знаком.
        lines = map(_clean, body.get_text().split("\u2028"))
        return "\n\n".join(dict.fromkeys(
            t for t in lines if len(t) > 1 and t.lower() != "все фото"))[:3500]
    paras = [t for t in (_clean(p.get_text()) for p in body.find_all("p"))
             if len(t) > 40]
    if not paras:
        body = BeautifulSoup(str(body), "html.parser")
        for junk in body.select("script, style, nav, header, footer, aside, "
                                "form, button, ul, h1"):
            junk.decompose()
        for br in body.find_all("br"):
            br.replace_with("\n")
        for block in body.find_all(["div", "section", "li", "td", "blockquote"]):
            block.append("\n")
        paras = [t for t in map(_clean, body.get_text().split("\n")) if len(t) > 40]
    return "\n\n".join(dict.fromkeys(paras))[:3500]


def _cover(node, only_body: bool = True) -> str:
    """Первая содержательная картинка. Иконки интерфейса не в /upload/."""
    for im in node.select("img"):
        src = im.get("src", "")
        if "/upload/" not in src:
            continue
        try:
            blob = requests.get(urljoin(BASE, src), timeout=25,
                                headers={"User-Agent": UA}).content
            return mediastore.store(blob)
        except Exception as e:
            log.debug("обложка %s не забралась: %s", src, e)
    return ""


def sync_once() -> int:
    """Один заход за новостями. Возвращает, сколько добавилось."""
    try:
        items = _listing()
    except Exception as e:
        log.warning("список новостей не загрузился: %s", e)
        return 0
    if not items:
        log.warning("на странице новостей ничего не нашлось — возможно, "
                    "изменилась вёрстка miet.ru")
        return 0

    added = 0
    refill = REFILL
    for num, url, title in items:
        # Полный текст тянем только за теми, которых у нас ещё нет: иначе
        # каждый заход означал бы десяток лишних запросов к чужому сайту.
        if not posts.add_news(num, title, "", url):
            # Уже есть, но без текста: страница не открылась или не
            # разобралась. Пробуем ещё, понемногу за заход.
            if refill and posts.news_without_text(num):
                refill -= 1
                posts.update_news(num, _article(url)[0])
            continue
        text, media = _article(url)
        posts.update_news(num, text, media)
        added += 1
    if added:
        log.info("новостей с miet.ru добавлено: %d", added)
    return added


def run_in_background() -> threading.Thread:
    """Фоновый сбор. Ошибки не выпускает наружу — бот важнее новостей."""
    def loop():
        # Небольшая задержка на старте: сначала должен подняться опрос
        # Telegram, иначе первый заход за новостями задержит ответы людям.
        time.sleep(20)
        while True:
            try:
                sync_once()
            except Exception:
                log.exception("сбор новостей сорвался")
            time.sleep(EVERY)

    t = threading.Thread(target=loop, name="news", daemon=True)
    t.start()
    return t
