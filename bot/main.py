# -*- coding: utf-8 -*-
"""
Бот расписания НИУ МИЭТ.

    pip install -r requirements.txt
    set BOT_TOKEN=123456:AA...
    set WEBAPP_URL=https://ваш-домен      (необязательно)
    python -m bot.main

Три режима работы:
  • личка — команды, выбор группы, кнопка мини-приложения;
  • inline — @бот в любом чате вставляет карточку с рабочими кнопками;
  • кнопки — переключают день и неделю прямо в сообщении.
"""
from __future__ import annotations

import datetime as dt
import functools
import logging
import os
import re
import sys
import time

import telebot
from telebot import apihelper, types
from telebot.apihelper import ApiTelegramException

from . import analytics
from . import api as web          # HTTP-API мини-приложения; schedule_api ниже
from . import keyboards as kbs
from . import directory
from . import news_feed
from . import media as mediastore
from . import morning
from . import notify
from . import orioks_watch
from . import posts as feed
from . import publish
from . import raffle
from . import render
from . import rich
from . import schedule_api as api
from . import storage
from . import uptime
from . import webapp as webapp_watch

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("miet-bot")


class ShortNetworkErrors(logging.Filter):
    """
    Сворачивает простыни telebot про обрыв связи в одну строку.

    Через VPN или корпоративный прокси соединение с api.telegram.org рвётся
    раз в несколько минут — infinity_polling переподключается сам, но на
    каждый обрыв кладёт в лог полный трейсбек на сотню строк, и за час их
    набегает на треть мегабайта. Сообщение оставляем, полотно убираем.
    """

    NOISE = ("Connection aborted", "ConnectionResetError", "ConnectionError",
             "ReadTimeout", "Max retries exceeded", "Connection reset")

    # Первая строка сообщения у telebot — служебное «Exception traceback:»,
    # а настоящая причина лежит в самом низу полотна. Её и достаём.
    CAUSE = re.compile(r"^\s*(?:\w+\.)*(\w*(?:Error|Exception))\b[:\s](.*)$")

    def _cause(self, text: str) -> str:
        for line in reversed(text.strip().splitlines()):
            m = self.CAUSE.match(line)
            if m:
                return f"{m.group(1)}: {m.group(2).strip()}"[:110]
        return text.strip().splitlines()[0][:110]

    def filter(self, record: logging.LogRecord) -> bool:
        text = str(record.getMessage())
        if any(n in text for n in self.NOISE):
            record.msg = ("связь с Telegram оборвалась, переподключаюсь — "
                          + self._cause(text))
            record.args = ()
            record.exc_info = None
            record.levelno, record.levelname = logging.WARNING, "WARNING"
        return True


telebot.logger.addFilter(ShortNetworkErrors())

def load_env(path: str = ".env") -> None:
    """
    Читает .env, если он есть. Файл лежит в .gitignore — токен не должен
    попадать в репозиторий. Уже заданные переменные окружения не трогаем:
    в проде настройки приходят оттуда, а не из файла.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = os.path.join(root, path)
    if not os.path.exists(p):
        return
    for line in open(p, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
# Адрес мини-приложения — общий для кнопки меню, клавиатур и утренней
# рассылки. Считает его bot/webapp.py: раньше эта логика жила в трёх
# местах и разъезжалась.
WEBAPP_URL = webapp_watch.app_url()

if not BOT_TOKEN:
    sys.exit("Не задан BOT_TOKEN. Получи токен у @BotFather и положи в переменную "
             "окружения:\n    set BOT_TOKEN=123456:AA...")

# Мини-приложение Telegram открывает только по https, локальный адрес
# он молча проигнорирует — лучше сразу не показывать кнопку.
if WEBAPP_URL and not WEBAPP_URL.startswith("https://"):
    log.warning("WEBAPP_URL не https — кнопка мини-приложения показана не будет")
    WEBAPP_URL = ""


def app_url(uid: int | None = None) -> str | None:
    """
    Адрес приложения для ЭТОГО человека — обычный или запасной.

    Почти для всех он один и тот же, поэтому кнопка меню и inline-ссылки
    по-прежнему собираются из общего WEBAPP_URL. Но тому, у кого прямой
    путь до Amvera обрывается, кнопки должны вести через воркер
    Cloudflare, иначе он жмёт их и не открывает ничего — и так каждый
    день. Выбор человек делает сам командой /fix, хранится он в базе.
    """
    if not WEBAPP_URL:
        return None
    return webapp_watch.app_url_for(uid) or None

# Через VPN связь с api.telegram.org рвётся раз в несколько минут. Опрос от
# этого восстанавливается сам, а вот ответ пользователю — нет: запрос падал
# с ConnectionError, обработчик умирал, и человек не получал ничего. Здесь
# повторы включены на все вызовы Bot API, включая отправку сообщений.
apihelper.RETRY_ON_ERROR = True
apihelper.MAX_RETRIES = 5        # цикл делает MAX_RETRIES-1 попыток
apihelper.RETRY_TIMEOUT = 1

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", threaded=True)
BOT_USERNAME = ""

INLINE_LIMIT = 4     # сколько вариантов показать в inline-подсказке
INLINE_FETCH = 2     # из них — за сколькими можно сходить в сеть

# Премиум-эмодзи Telegram отдаёт не всем: в личку их можно слать, если
# владелец бота — Premium, а во вставленные через inline сообщения — только
# если у бота куплено имя на Fragment. Заранее это не проверить, поэтому
# пробуем и запоминаем отказ: один раз получили ошибку — дальше шлём
# обычными эмодзи, не дёргая Telegram впустую.
_custom_emoji = {"direct": True, "inline": True}

# Rich-сообщения (Bot API 10.1+) дают настоящие таблицы и кнопки в тексте.
# Если сервер или клиент их не примет — молча возвращаемся к обычным
# сообщениям с цитатами: они работают везде.
class Switch(dict):
    """
    Флаги «Telegram это принимает». Отказ помним четверть часа, не вечно:
    причина бывает временной, а раньше один отказ оставлял всех без
    таблиц до следующего перезапуска контейнера.
    """

    MEMORY = 15 * 60

    def __init__(self, *names: str):
        super().__init__({n: True for n in names})
        self.since: dict[str, float] = {}

    def __setitem__(self, name: str, on: bool) -> None:
        super().__setitem__(name, on)
        self.since[name] = time.time()

    def __getitem__(self, name: str) -> bool:
        if not super().__getitem__(name) and time.time() - self.since[name] > self.MEMORY:
            self[name] = True
        return super().__getitem__(name)


_rich = Switch("direct", "inline")

# Отказы про одного человека или одно сообщение. К таблицам отношения не
# имеют: человек закрыл личку, сообщение удалили, кнопка устарела.
PERSONAL = ("blocked by the user", "user is deactivated", "chat not found",
            "message to edit not found", "message can't be edited",
            "message_id_invalid", "query is too old",
            "bot was kicked", "not enough rights", "have no rights")


def is_personal(e: ApiTelegramException) -> bool:
    text = str(e).lower()
    return e.error_code == 403 or any(p in text for p in PERSONAL)


def rich_failed(scope: str, e: ApiTelegramException) -> None:
    """
    Отключает таблицы, если дело в них. Беду одного человека отдаёт
    дальше — обычная карточка ему тоже не дойдёт. Временный сбой Telegram
    (429, 5xx) таблиц не отключает, но обычную карточку попробовать стоит.
    """
    if is_personal(e):
        raise e
    if e.error_code != 429 and e.error_code < 500:
        _rich[scope] = False


def _custom_emoji_rejected(e: Exception) -> bool:
    """
    Только про премиум-эмодзи. Ловить здесь «can't parse entities» нельзя:
    это была бы наша же ошибка в разметке, а откат на обычные эмодзи её
    молча спрятал бы — сообщение ушло бы, а баг остался.
    """
    text = str(e).upper()
    return "CUSTOM_EMOJI" in text or "CUSTOM EMOJI" in text


def with_emoji_fallback(send, scope: str = "direct"):
    """
    Вызывает send(custom=True); если Telegram отказал именно из-за
    премиум-эмодзи — повторяет с обычными и запоминает это для scope.
    """
    if _custom_emoji.get(scope):
        try:
            return send(True)
        except ApiTelegramException as e:
            if not _custom_emoji_rejected(e):
                raise
            _custom_emoji[scope] = False
            log.warning("Telegram не принял премиум-эмодзи (%s): %s — "
                        "перехожу на обычные", scope, e)
    return send(False)


# ─────────────────────────── помощники ───────────────────────────

def user_ctx(user_id: int) -> dict:
    return storage.get_user(user_id)


def seen(user: types.User, what: str, throttle: int = 0) -> bool:
    """
    Отмечает обращение к боту и отвечает на вопрос «работать ли дальше».

    Заблокированному из админки бот молчит совсем: любой ответ, даже отказ,
    даёт повод написать ещё раз. Учёт обёрнут в try целиком — упавшая база
    статистики не повод не показать человеку расписание.
    """
    try:
        analytics.note_bot({
            "id": user.id,
            "username": user.username,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "language_code": getattr(user, "language_code", None),
            "is_premium": getattr(user, "is_premium", False),
        }, what, throttle=throttle)
        return not analytics.is_blocked(user.id)
    except Exception as e:
        log.warning("учёт обращения не записался: %s", e)
        return True


def today_slot() -> tuple[int, int]:
    """
    (сдвиг недели, день) для «сегодня».

    В воскресенье показываем понедельник — БЛИЖАЙШИЙ, то есть уже
    следующей недели: раньше воскресным вечером бот открывал понедельник
    шестидневной давности. Порт nearestDay из js/schedule.js.
    """
    d = api.today().isoweekday()
    return (0, d) if d <= 6 else (1, 1)


def pick_day(off: int | None, day: int | None) -> tuple[int, int]:
    """Чего не выбрали — берём от сегодняшнего дня."""
    near_off, near_day = today_slot()
    if off is None:
        off = near_off if day is None else 0
    return api.clamp_off(off), near_day if day is None else max(1, min(6, day))


def sched_for(group: str, uid: int | None = None) -> dict:
    """Расписание группы с временем 3-й пары по обеду, который указал человек."""
    return api.with_lunch(api.fetch_schedule(group), storage.lunch_for(uid, group))


def build_rich_day(group: str, off: int | None = None, day: int | None = None,
                   shift: int = 0, webapp: bool = True, custom: bool = True,
                   uid: int | None = None) -> tuple[str, dict, int]:
    """Та же карточка дня, но разметкой Rich HTML — с таблицей и кнопками.
    `off` — сдвиг в неделях от текущей (None — текущая)."""
    sched = sched_for(group, uid)
    if uid is not None:
        shift = storage.shift_for(uid, sched["semestr"])
    cur_week = api.week_of_cycle(api.today(), sched["semestr"], shift)
    off, d = pick_day(off, day)
    w = (cur_week + off) % 4
    html = rich.day_html(group, sched, w, d, cur_week, custom=custom,
                         webapp_url=app_url(uid) if webapp else None, off=off)
    return html, sched, cur_week


def build_day(group: str, off: int | None = None, day: int | None = None,
              shift: int = 0, webapp: bool = True, custom: bool = True,
              uid: int | None = None
              ) -> tuple[str, types.InlineKeyboardMarkup, dict, int]:
    """
    Готовит текст и клавиатуру карточки дня.

    webapp=False обязателен для inline-результатов: Telegram запрещает
    кнопки web_app во вставляемых сообщениях и отклоняет весь
    answerInlineQuery целиком, а не просто игнорирует кнопку.
    """
    sched = sched_for(group, uid)
    if uid is not None:
        shift = storage.shift_for(uid, sched["semestr"])
    cur_week = api.week_of_cycle(api.today(), sched["semestr"], shift)
    off, d = pick_day(off, day)
    w = (cur_week + off) % 4
    text = render.schedule_card(group, sched, w, d, cur_week, custom=custom, off=off)
    kb = kbs.day_keyboard(group, sched, w, d, cur_week,
                          app_url(uid) if webapp else None, off=off)
    return text, kb, sched, cur_week


def safe_edit(call: types.CallbackQuery, text: str | None,
              markup: types.InlineKeyboardMarkup | None,
              rich_html: str | None = None) -> None:
    """
    Правит сообщение и в личке, и во вставленном через inline.
    У inline-сообщения нет message_id — только inline_message_id.
    С rich_html уходит структурная разметка вместо обычного текста.
    """
    kw = {"reply_markup": markup}
    if rich_html is not None:
        kw["rich_message"] = types.InputRichMessage(html=rich_html)
    else:
        kw["disable_web_page_preview"] = True
    try:
        if call.inline_message_id:
            bot.edit_message_text(text, inline_message_id=call.inline_message_id, **kw)
        else:
            bot.edit_message_text(text, chat_id=call.message.chat.id,
                                  message_id=call.message.message_id, **kw)
    except ApiTelegramException as e:
        # Нажали ту же кнопку ещё раз — Telegram ругается, но это не ошибка.
        if "message is not modified" not in str(e):
            raise


def group_saved_text(group: str) -> str:
    """Подтверждение выбора + ссылка, по которой настроятся одногруппники."""
    text = f"✅ Группа <b>{render.esc(group)}</b> сохранена"
    if BOT_USERNAME:
        link = kbs.share_link(BOT_USERNAME, group)
        text += ("\n\nКинь одногруппникам — у них выберется та же группа:\n"
                 f"{link}")
    return text


def edit_day(call: types.CallbackQuery, group: str, off: int | None,
             day: int | None, shift: int, scope: str,
             uid: int | None = None) -> None:
    """Перерисовывает карточку дня в уже отправленном сообщении."""
    webapp = not call.inline_message_id      # web_app в inline запрещён
    if _rich[scope]:
        try:
            return with_emoji_fallback(lambda c: safe_edit(
                call, None, None,
                rich_html=build_rich_day(group, off, day, shift,
                                         webapp=webapp, custom=c,
                                         uid=uid)[0]), scope)
        except ApiTelegramException as e:
            rich_failed(scope, e)
            log.warning("rich-правка недоступна (%s) — перехожу на обычные", e)
    with_emoji_fallback(
        lambda c: safe_edit(call, *build_day(group, off, day, shift,
                                             webapp=webapp, custom=c,
                                             uid=uid)[:2]),
        scope)


def show_prefixes(call: types.CallbackQuery, groups: list[str],
                  current: str | None, scope: str) -> None:
    """Перерисовывает сообщение в список направлений."""
    if _rich[scope]:
        try:
            return with_emoji_fallback(lambda c: safe_edit(
                call, None, None,
                rich_html=rich.prefixes_html(groups, current, custom=c)), scope)
        except ApiTelegramException as e:
            rich_failed(scope, e)
            log.warning("rich-выбор в правке недоступен (%s)", e)
    safe_edit(call, "🎓 <b>Выбор группы</b>\n\nСначала направление, потом номер.",
              kbs.prefixes_keyboard(groups, current))


def show_group_list(call: types.CallbackQuery, groups: list[str], prefix: str,
                    current: str | None, scope: str) -> None:
    """Перерисовывает сообщение в список групп выбранного направления."""
    if _rich[scope]:
        try:
            return with_emoji_fallback(lambda c: safe_edit(
                call, None, None,
                rich_html=rich.group_list_html(groups, prefix, current,
                                               custom=c)), scope)
        except ApiTelegramException as e:
            rich_failed(scope, e)
            log.warning("rich-список групп недоступен (%s)", e)
    safe_edit(call,
              f"🎓 <b>{render.esc(prefix)}</b>\n\nНажми свою группу — "
              f"расписание откроется сразу.",
              kbs.group_list_keyboard(groups, prefix, current))


def ask_group(chat_id: int, current: str | None = None) -> None:
    """
    Показывает выбор группы кнопками: сначала направление, потом номер.
    Ввод названием тоже работает — но искать в списке проще, чем помнить,
    как именно записана твоя группа.
    """
    try:
        groups = api.fetch_groups()
    except Exception:
        groups = []

    if groups and _rich["direct"]:
        try:
            return with_emoji_fallback(lambda c: bot.send_rich_message(
                chat_id, types.InputRichMessage(
                    html=rich.prefixes_html(groups, current, custom=c))))
        except ApiTelegramException as e:
            rich_failed("direct", e)
            log.warning("rich-выбор группы недоступен (%s)", e)

    if groups:
        return bot.send_message(
            chat_id,
            "🎓 <b>Выбор группы</b>\n\nСначала направление, потом номер. "
            "Или просто пришли название — например <code>ПИН-31</code>.",
            reply_markup=kbs.prefixes_keyboard(groups, current))

    bot.send_message(
        chat_id,
        "👥 <b>Какая у тебя группа?</b>\n\n"
        "Отправь название — например <code>ПИН-31</code>.",
        disable_web_page_preview=True)


# ─────────────────────────── команды ───────────────────────────

def catch_invite(user: types.User, code: str) -> None:
    """
    Человек пришёл по чужой ссылке. Записываем, кому он достанется.

    Фото профиля бот спрашивает сам: в сообщении его нет, а без него
    пустой аккаунт неотличим от живого студента без ника. Спрос
    необязательный — Telegram может ответить отказом (закрытый профиль),
    и это не повод терять приглашение: тогда считаем, что фото нет, а
    решает всё равно наличие ника или премиума.

    Всё завёрнуто в try: /start обязан ответить расписанием, даже если
    учёт розыгрыша целиком лёг.
    """
    try:
        photo = False
        try:
            got = bot.get_user_profile_photos(user.id, limit=1)
            photo = bool(getattr(got, "total_count", 0))
        except Exception as e:                              # noqa: BLE001
            log.info("фото профиля %s не спросилось: %s", user.id, e)
        raffle.attach({
            "id": user.id,
            "username": user.username,
            "premium": getattr(user, "is_premium", False),
            "photo": photo,
        }, code, source="bot")
    except Exception:                                       # noqa: BLE001
        log.exception("приглашение по коду %s не записалось", code)


@bot.message_handler(commands=["start"])
def cmd_start(m: types.Message) -> None:
    if not seen(m.from_user, "/start"):
        return
    ctx = user_ctx(m.from_user.id)

    # Диплинк t.me/бот?start=ПИН-31 — чтобы одногруппники настраивались
    # в одно нажатие по присланной ссылке.
    parts = (m.text or "").split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ""

    # Приглашение по чужой ссылке разбирается ПЕРЕД группой: оно засчитается
    # позже, когда человек группу выберет, и порядок здесь такой, чтобы
    # ссылка «сразу с группой» тоже сработала — сперва закрепили, потом
    # поставили группу, и settle внутри set_group увидит закрепление.
    code = raffle.parse_code(payload)
    if code:
        catch_invite(m.from_user, code)
    elif payload:
        # Названия групп кириллические, а в start-параметр Telegram пускает
        # только [A-Za-z0-9_-] — поэтому там лежит base64url, а не сам текст.
        wanted = kbs.decode_group(payload)
        if wanted:
            try:
                matches = api.resolve_group(wanted, api.fetch_groups())
            except Exception:
                matches = []
            if len(matches) == 1:
                storage.set_group(m.from_user.id, matches[0], m.from_user.username)
                ctx = user_ctx(m.from_user.id)
                bot.send_message(
                    m.chat.id,
                    f"✅ Группа <b>{render.esc(matches[0])}</b> сохранена")

    try:
        groups = api.fetch_groups()
    except Exception:
        groups = []

    sent_rich = False
    if groups and _rich["direct"]:
        # Приветствие и выбор направления — одним сообщением: без группы
        # читать инструкцию и ждать второго сообщения незачем.
        try:
            with_emoji_fallback(lambda c: bot.send_rich_message(
                m.chat.id, types.InputRichMessage(
                    html=rich.start_html(m.from_user.first_name, groups,
                                         ctx["group"], BOT_USERNAME,
                                         app_url(m.from_user.id), custom=c))))
            sent_rich = True
        except ApiTelegramException as e:
            rich_failed("direct", e)
            log.warning("rich-приветствие недоступно (%s)", e)
        except Exception as e:
            # Сеть отвалилась посреди отправки. Простое сообщение короче и
            # уходит вернее — лучше отдать его, чем оставить человека без
            # ответа на самую первую команду.
            log.warning("приветствие не отправилось (%s), пробую обычным", e)

    if not sent_rich:
        try:
            bot.send_message(
                m.chat.id,
                render.start_text(m.from_user.first_name),
                reply_markup=kbs.start_keyboard(app_url(m.from_user.id),
                                                BOT_USERNAME, ctx["group"]),
                disable_web_page_preview=True)
            if not ctx["group"]:
                ask_group(m.chat.id)
        except Exception as e:
            log.error("не удалось ответить на /start: %s", e)
            return

    if ctx["group"]:
        send_day(m.chat.id, ctx["group"], shift=ctx["shift"], uid=m.from_user.id)


@bot.message_handler(commands=["help"])
def cmd_help(m: types.Message) -> None:
    if not seen(m.from_user, "/help"):
        return
    bot.send_message(m.chat.id, render.help_text(BOT_USERNAME),
                     disable_web_page_preview=True)


@bot.message_handler(commands=["today", "segodnya"])
def cmd_today(m: types.Message) -> None:
    if not seen(m.from_user, "/today"):
        return
    ctx = user_ctx(m.from_user.id)
    if not ctx["group"]:
        return ask_group(m.chat.id)
    send_day(m.chat.id, ctx["group"], shift=ctx["shift"], uid=m.from_user.id)


@bot.message_handler(commands=["tomorrow"])
def cmd_tomorrow(m: types.Message) -> None:
    if not seen(m.from_user, "/tomorrow"):
        return
    ctx = user_ctx(m.from_user.id)
    if not ctx["group"]:
        return ask_group(m.chat.id)
    today = api.today()
    tomorrow = today + dt.timedelta(days=1)
    day = tomorrow.isoweekday()
    if day > 6:                     # воскресенье — показываем понедельник
        tomorrow, day = tomorrow + dt.timedelta(days=1), 1
    # Сдвиг недели, а не номер в цикле: завтра может быть уже в следующей.
    off = (api.monday_of(tomorrow) - api.monday_of(today)).days // 7
    send_day(m.chat.id, ctx["group"], off=off, day=day,
             shift=ctx["shift"], uid=m.from_user.id)


@bot.message_handler(commands=["week"])
def cmd_week(m: types.Message) -> None:
    if not seen(m.from_user, "/week"):
        return
    ctx = user_ctx(m.from_user.id)
    if not ctx["group"]:
        return ask_group(m.chat.id)
    sched = sched_for(ctx["group"], m.from_user.id)
    # shift_for, а не ctx["shift"]: поправка прошлого семестра не действует.
    cur = api.week_of_cycle(api.today(), sched["semestr"],
                            storage.shift_for(m.from_user.id, sched["semestr"]))
    if _rich["direct"]:
        try:
            return with_emoji_fallback(lambda c: bot.send_rich_message(
                m.chat.id, types.InputRichMessage(
                    html=rich.week_html(ctx["group"], sched, cur, cur, custom=c,
                                        webapp_url=app_url(m.from_user.id)))))
        except ApiTelegramException as e:
            rich_failed("direct", e)
            log.warning("rich-свод недоступен (%s)", e)
    with_emoji_fallback(lambda c: bot.send_message(
        m.chat.id, render.week_card(ctx["group"], sched, cur, cur, custom=c),
        reply_markup=kbs.week_keyboard(ctx["group"], cur,
                                       app_url(m.from_user.id)),
        disable_web_page_preview=True))


@bot.message_handler(commands=["support", "about"])
def cmd_support(m: types.Message) -> None:
    if not seen(m.from_user, "/support"):
        return
    if _rich["direct"]:
        try:
            return with_emoji_fallback(lambda c: bot.send_rich_message(
                m.chat.id, types.InputRichMessage(
                    html=rich.support_html(custom=c,
                                           webapp_url=app_url(m.from_user.id)))))
        except ApiTelegramException as e:
            rich_failed("direct", e)
            log.warning("rich-поддержка недоступна (%s)", e)
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton(
        "Написать автору", url=f"https://t.me/{render.OWNER}"))
    bot.send_message(m.chat.id, render.support_text(), reply_markup=kb,
                     disable_web_page_preview=True)


@bot.message_handler(commands=["fix"])
def cmd_fix(m: types.Message) -> None:
    """
    «Приложение не открывается» — и что с этим можно сделать.

    Жалоба выглядит всегда одинаково: «Не удалось загрузить MIET,
    ERR_CONNECTION_CLOSED». Это оборванное соединение, и рвётся оно по
    дороге к нам, а не у нас (наш перезапуск человек увидел бы как 503).
    Чаще всего дело в том, что Telegram у человека работает через VPN, и
    до российского адреса Amvera трафик из-за рубежа доходит не всегда.
    Помочь тут можно только вторым путём — через воркер Cloudflare.
    """
    if not seen(m.from_user, "/fix"):
        return
    uid = m.from_user.id
    ctx = user_ctx(uid)
    if not webapp_watch.mirror_url():
        return bot.send_message(uid, render.fix_no_mirror_text(),
                                disable_web_page_preview=True)
    on = storage.mirror_on(uid)
    kb = types.InlineKeyboardMarkup()
    link = kbs.webapp_link(app_url(uid), ctx["group"])
    if link:
        kb.row(types.InlineKeyboardButton(
            "📱 Открыть приложение", web_app=types.WebAppInfo(url=link)))
    kb.row(types.InlineKeyboardButton(
        ("• " if on else "") + "Запасной вход",
        callback_data=kbs.cb("entry", "mirror")),
        types.InlineKeyboardButton(
        ("• " if not on else "") + "Обычный",
        callback_data=kbs.cb("entry", "main")))
    bot.send_message(uid, render.fix_text(on), reply_markup=kb,
                     disable_web_page_preview=True)


def point_menu_for(uid: int) -> None:
    """
    Личная кнопка меню — та, что слева от поля ввода.

    Она ставится на человека отдельно от общей: у Telegram кнопка меню
    задаётся либо всем сразу, либо конкретному чату, и человеку на
    запасном входе нужна именно вторая. Без этого он переключился бы, а
    самая заметная кнопка в чате вела бы его по-прежнему в никуда.
    """
    link = kbs.webapp_link(app_url(uid))
    if not link:
        return
    try:
        bot.set_chat_menu_button(chat_id=uid, menu_button=types.MenuButtonWebApp(
            type="web_app", text="Приложение",
            web_app=types.WebAppInfo(url=link)))
    except ApiTelegramException as e:
        log.info("личная кнопка меню для %s не встала: %s", uid, e)


def repoint_mirror_users() -> None:
    """
    Зеркало умерло или ожило — переставляем личные кнопки тем, кто на
    запасном входе. Сами они узнали бы об этом, только нажав кнопку и
    увидев ошибку. Выбор человека в базе не трогаем: оживёт зеркало —
    кнопка сама вернётся туда.
    """
    # Владельцу кнопку на зеркало ставили и в обход /fix, так что в
    # базе его отметки может не быть, — его переставляем всегда.
    ids = sorted(set(storage.mirror_ids()) | web.admin_ids())
    for uid in ids:
        point_menu_for(uid)
        time.sleep(0.1)             # Telegram не любит очередей
    if ids:
        log.info("личные кнопки переставлены: %d чел.", len(ids))


@bot.message_handler(commands=["group"])
def cmd_group(m: types.Message) -> None:
    if not seen(m.from_user, "/group"):
        return
    ask_group(m.chat.id, user_ctx(m.from_user.id)["group"])


@bot.message_handler(commands=["shift"])
def cmd_shift(m: types.Message) -> None:
    if not seen(m.from_user, "/shift"):
        return
    ctx = user_ctx(m.from_user.id)
    base = None                         # неделя цикла без поправки
    shift = ctx["shift"]
    if ctx["group"]:
        try:
            sem = api.fetch_schedule(ctx["group"])["semestr"]
            base = api.week_of_cycle(api.today(), sem)
            shift = storage.shift_for(m.from_user.id, sem)
        except Exception:
            pass
    kb = types.InlineKeyboardMarkup()
    if base is not None:
        # Спрашиваем «какая неделя сейчас» словами официального расписания,
        # а не «+1, +2»: кнопка несёт сдвиг, который к этой неделе приводит.
        btns = [types.InlineKeyboardButton(
            ("• " if (base + shift) % 4 == w else "") + api.week_name(w),
            callback_data=kbs.cb("shift", (w - base) % 4)) for w in range(4)]
        kb.row(*btns[:2])
        kb.row(*btns[2:])
        text = ("🔧 <b>Поправка недели</b>\n\n"
                "Бот считает неделю от начала семестра. Сейчас у него "
                f"<b>{api.week_name(base + shift)}</b>. Если в официальном "
                "расписании другая — выбери её.")
    else:
        kb.row(*[types.InlineKeyboardButton(
            ("• " if ctx["shift"] == s else "") + (f"+{s}" if s else "0"),
            callback_data=kbs.cb("shift", s)) for s in range(4)])
        text = ("🔧 <b>Поправка недели</b>\n\n"
                "Цикл в МИЭТе четырёхнедельный. Бот считает неделю от начала семестра — "
                "если счёт разошёлся с деканатом, сдвинь на нужное число.\n\n"
                f"Сейчас: <b>{'без сдвига' if not ctx['shift'] else '+' + str(ctx['shift'])}</b>")
    bot.send_message(m.chat.id, text, reply_markup=kb)


LUNCH_TEXT = ("🍽 <b>Обед группы {group}</b>\n\n"
              "Обед в МИЭТ — 40 минут: после 2-й пары (11:50) или после 3-й (13:20). "
              "От этого зависит 3-я пара: <b>12:00–13:20</b> или <b>12:30–13:50</b>. "
              "Сайт МИЭТ этого не пишет — выбери, как у вас.\n\n"
              "<i>Выбор общий с приложением.</i>")


@bot.message_handler(commands=["lunch"])
def cmd_lunch(m: types.Message) -> None:
    if not seen(m.from_user, "/lunch"):
        return
    ctx = user_ctx(m.from_user.id)
    if not ctx["group"]:
        return ask_group(m.chat.id)
    cur = storage.lunch_for(m.from_user.id, ctx["group"])
    mark = lambda v: "• " if cur == v else ""  # noqa: E731
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton(mark("after3") + "После 3-й пары · 3-я в 12:00",
                                      callback_data=kbs.cb("lunch", "after3")))
    kb.row(types.InlineKeyboardButton(mark("after2") + "После 2-й пары · 3-я в 12:30",
                                      callback_data=kbs.cb("lunch", "after2")))
    kb.row(types.InlineKeyboardButton(mark(None) + "Не знаю — показывать оба",
                                      callback_data=kbs.cb("lunch", "none")))
    bot.send_message(m.chat.id, LUNCH_TEXT.format(group=render.esc(ctx["group"])), reply_markup=kb)


SITE_SILENT = ("⚠️ Сайт МИЭТ сейчас не отвечает, а сохранённой копии нет. "
               "Попробуй через пару минут.")


def send_day(chat_id: int, group: str, off: int | None = None,
             day: int | None = None, shift: int = 0,
             uid: int | None = None) -> None:
    """Шлёт карточку дня: сначала таблицей, при отказе — цитатами."""
    if _rich["direct"]:
        try:
            return with_emoji_fallback(lambda c: bot.send_rich_message(
                chat_id,
                types.InputRichMessage(
                    html=build_rich_day(group, off, day, shift, custom=c,
                                       uid=uid)[0])))
        except ApiTelegramException as e:
            rich_failed("direct", e)
            log.warning("rich-сообщения недоступны (%s) — перехожу на обычные", e)
        except Exception:
            log.exception("расписание не загрузилось")
            return bot.send_message(chat_id, SITE_SILENT)

    def attempt(custom: bool):
        text, kb, _, _ = build_day(group, off, day, shift, custom=custom,
                                   uid=uid)
        return bot.send_message(chat_id, text, reply_markup=kb,
                                disable_web_page_preview=True)
    try:
        with_emoji_fallback(attempt)
    except ApiTelegramException as e:
        log.warning("не отправилось: %s", e)
        if not is_personal(e):
            bot.send_message(chat_id, "⚠️ Не получилось показать расписание — "
                                      "попробуй ещё раз или напиши /support")
    except Exception:
        log.exception("расписание не загрузилось")
        bot.send_message(chat_id, SITE_SILENT)


# ─────────────────────── посты в ленту ───────────────────────

def rights(user_id: int) -> dict:
    """Права этого человека — тем же способом, что и в мини-приложении."""
    return analytics.identity(user_id, web.admin_ids())


def author_label(me: dict) -> str:
    """Подпись автора: должность, а не имя. Совпадает с api._label."""
    return web._label(me)


@bot.message_handler(commands=["post"])
def cmd_post(m: types.Message) -> None:
    if not seen(m.from_user, "/post"):
        return
    me = rights(m.from_user.id)
    if not analytics.can(me, "posts_write"):
        return bot.send_message(
            m.chat.id,
            "✍️ Писать в ленту могут те, кому выдано право.\n\n"
            "Если оно нужно — напиши владельцу приложения.")
    publish.start(m.from_user.id, author_label(me))
    anon = ("\n\nМожно отправить анонимно — тогда пост увидят после "
            "одобрения." if not analytics.can(me, "posts_anon") else
            "\n\nМожно отправить анонимно — подпись будет «Анонимно».")
    bot.send_message(
        m.chat.id,
        "✍️ <b>Новый пост</b>\n\nПришли текст одним сообщением. "
        "Следом можно отправить фотографию — она станет обложкой." + anon +
        "\n\nОтменить — /cancel")


@bot.message_handler(commands=["cancel"])
def cmd_cancel(m: types.Message) -> None:
    if not seen(m.from_user, "/cancel"):
        return
    if publish.draft_of(m.from_user.id):
        publish.drop(m.from_user.id)
        return bot.send_message(m.chat.id, "Черновик убран.")
    bot.send_message(m.chat.id, "Отменять нечего.")


@bot.message_handler(content_types=["photo"], chat_types=["private"])
def on_photo(m: types.Message) -> None:
    """Фотография имеет смысл только как обложка начатого поста."""
    if not seen(m.from_user, "фото"):
        return
    if not publish.draft_of(m.from_user.id):
        return bot.send_message(
            m.chat.id, "Пришли номер группы текстом — расписание я покажу по нему. "
                       "А фотография пригодится, если начнёшь пост через /post.")
    try:
        # Последний размер — самый крупный из тех, что предлагает Telegram.
        info = bot.get_file(m.photo[-1].file_id)
        blob = bot.download_file(info.file_path)
    except Exception as e:
        log.warning("фотография не скачалась: %s", e)
        return bot.send_message(m.chat.id, "⚠️ Фотография не скачалась, попробуй ещё раз.")
    if not publish.take_photo(m.from_user.id, blob):
        return bot.send_message(m.chat.id, "⚠️ Такую картинку принять не могу.")
    d = publish.draft_of(m.from_user.id)
    if d and d["step"] == "text":
        return bot.send_message(m.chat.id, "Фотография принята. Теперь пришли текст поста.")
    bot.send_message(m.chat.id, "Фотография принята.",
                     reply_markup=publish.keyboard_after_text())


def on_post_button(call: types.CallbackQuery, what: str) -> None:
    """Кнопки под черновиком: опубликовать, переключить анонимность, отменить."""
    uid = call.from_user.id
    d = publish.draft_of(uid)
    if not d:
        return bot.answer_callback_query(call.id, "Черновик уже не активен")

    if what == "cancel":
        publish.drop(uid)
        safe_edit(call, "Черновик убран.", None)
        return bot.answer_callback_query(call.id, "Отменено")

    me = rights(uid)

    if what == "anon":
        d["anon"] = not d["anon"]
        safe_edit(call, post_preview(d), publish.keyboard_after_text())
        return bot.answer_callback_query(
            call.id, "Подпись: Анонимно" if d["anon"] else "Подпись: должность")

    if what == "go":
        try:
            post = publish.publish(uid, me, author_label(me))
        except feed.Refused as e:
            return bot.answer_callback_query(call.id, str(e), show_alert=True)
        if post["status"] == "pending":
            safe_edit(call, "🕒 Пост отправлен на одобрение.\n\n"
                            "Анонимные посты появляются в ленте после проверки — "
                            "так подпись «Анонимно» остаётся тем, чему можно верить.",
                      None)
            notify_moderators(post, uid)
        else:
            safe_edit(call, "✅ Опубликовано. Пост уже в ленте приложения.", None)
        return bot.answer_callback_query(call.id, "Готово")

    bot.answer_callback_query(call.id)


def notify_moderators(post: dict, author_id: int) -> None:
    """
    Сообщает тем, кто одобряет посты, что в очереди появился новый.

    Без этого анонимный пост лежал бы в очереди до тех пор, пока кто-нибудь
    не заглянет в админку по своим делам.
    """
    text = ("🕒 <b>Пост ждёт одобрения</b>\n\n"
            f"{render.esc((post.get('text') or '')[:300])}\n\n"
            "Открой админку → «Модерация».")
    for admin_id in web.admin_ids():
        if admin_id == author_id:
            continue
        try:
            bot.send_message(admin_id, text, disable_web_page_preview=True)
        except ApiTelegramException as e:
            log.info("уведомление админу %s не ушло: %s", admin_id, e)


def post_preview(d: dict) -> str:
    body = render.esc(d["text"])[:600] or "<i>без текста</i>"
    return (f"📝 <b>Черновик</b>\n\n{body}\n\n"
            f"{'📷 с фотографией · ' if d['media'] else ''}"
            f"{'подпись: Анонимно' if d['anon'] else 'подпись: должность'}")


# ─────────────────── свободный текст: поиск группы ───────────────────

@bot.message_handler(content_types=["text"], chat_types=["private"])
def on_text(m: types.Message) -> None:
    query = (m.text or "").strip()
    if query.startswith("/"):
        return

    # Начатый пост важнее поиска группы: человек уже сказал, что пишет
    # в ленту, и «ПИН-31» в тексте поста — это текст, а не запрос.
    if publish.take_text(m.from_user.id, query):
        seen(m.from_user, "черновик поста")
        d = publish.draft_of(m.from_user.id)
        return bot.send_message(m.chat.id, post_preview(d),
                                reply_markup=publish.keyboard_after_text())

    # Сам текст запроса в учёт не идёт — только факт обращения.
    if not seen(m.from_user, "поиск группы"):
        return
    try:
        groups = api.fetch_groups()
    except Exception as e:
        log.info("список групп недоступен: %s", e)
        return bot.send_message(m.chat.id, SITE_SILENT)

    matches = api.resolve_group(query, groups)
    if not matches:
        return bot.send_message(
            m.chat.id,
            f"🔍 Не нашёл группу «{render.esc(query)}».\n"
            "Проверь написание — например <code>ПИН-31</code>.")

    if len(matches) == 1:
        g = matches[0]
        storage.set_group(m.from_user.id, g, m.from_user.username)
        bot.send_message(m.chat.id, group_saved_text(g),
                         disable_web_page_preview=True)
        return send_day(m.chat.id, g, shift=user_ctx(m.from_user.id)["shift"],
                        uid=m.from_user.id)

    bot.send_message(
        m.chat.id,
        f"Нашлось {len(matches)} — выбери свою:",
        reply_markup=kbs.group_choice_keyboard(matches))


# ─────────────────────────── кнопки ───────────────────────────

@bot.callback_query_handler(func=lambda c: True)
def on_callback(call: types.CallbackQuery) -> None:
    parts = kbs.parse_cb(call.data)
    action = parts[0] if parts else ""
    uid = call.from_user.id
    if not seen(call.from_user, "кнопка " + (action or "?")):
        return bot.answer_callback_query(call.id)
    shift = user_ctx(uid)["shift"]

    try:
        if action == "noop":
            return bot.answer_callback_query(call.id)

        # Отказ от утренней карточки. Первой веткой и без лишних
        # вопросов: человек нажал «не присылать» — значит не присылать,
        # а не «вы уверены?» и не «загляните в настройки».
        if call.data == morning.OFF_DATA:
            storage.set_morning(uid, False)
            bot.answer_callback_query(call.id, "Больше не пришлю")
            return bot.send_message(uid, render.morning_off_text())

        # Выбор входа в приложение. До разбора расписания: группы в
        # этих кнопках нет, а ведут они не в расписание вовсе.
        if action == "entry":
            want = len(parts) > 1 and parts[1] == "mirror"
            if want and not webapp_watch.mirror_url():
                return bot.answer_callback_query(
                    call.id, "Запасной вход ещё не настроен", show_alert=True)
            storage.set_mirror(uid, want)
            point_menu_for(uid)
            bot.answer_callback_query(
                call.id, "Запасной вход включён" if want else "Обычный вход")
            group = user_ctx(uid)["group"]
            link = kbs.webapp_link(app_url(uid), group)
            kb = types.InlineKeyboardMarkup()
            if link:
                kb.row(types.InlineKeyboardButton(
                    "📱 Открыть приложение", web_app=types.WebAppInfo(url=link)))
            kb.row(types.InlineKeyboardButton(
                ("• " if want else "") + "Запасной вход",
                callback_data=kbs.cb("entry", "mirror")),
                types.InlineKeyboardButton(
                ("• " if not want else "") + "Обычный",
                callback_data=kbs.cb("entry", "main")))
            return safe_edit(call, render.fix_text(want), kb)

        # Кнопки под черновиком поста. Отдельной веткой до всего остального:
        # к расписанию они отношения не имеют, и группы в них нет.
        if call.data.startswith("post:"):
            return on_post_button(call, call.data.split(":", 1)[1])

        scope = "inline" if call.inline_message_id else "direct"

        if action == "D":                       # день недели со сдвигом от текущей
            off, day, group = api.clamp_off(int(parts[1])), int(parts[2]), parts[3]
            edit_day(call, group, off, day, shift, scope, uid)
            return bot.answer_callback_query(call.id)

        if action == "d":                       # старые кнопки: номер в цикле
            # В уже отправленных сообщениях лежит номер недели цикла (0..3).
            # Трактуем его как ближайшую такую неделю впереди — не назад.
            week, day, group = int(parts[1]) % 4, int(parts[2]), parts[3]
            sem = sched_for(group, uid)["semestr"]
            cur = api.week_of_cycle(api.today(), sem, storage.shift_for(uid, sem))
            edit_day(call, group, api.ahead_off(week, cur), day, shift, scope, uid)
            return bot.answer_callback_query(call.id)

        if action == "today":                   # вернуться на сегодня
            group = parts[1]
            edit_day(call, group, None, None, shift, scope, uid)
            return bot.answer_callback_query(call.id, "Сегодня")

        if action in ("w", "W"):                # свод на неделю
            group = parts[2]
            sched = sched_for(group, uid)
            cur = api.week_of_cycle(api.today(), sched["semestr"],
                                    storage.shift_for(uid, sched["semestr"]))
            # «W» несёт сдвиг от текущей недели, старое «w» — номер в цикле.
            off = (api.clamp_off(int(parts[1])) if action == "W"
                   else api.ahead_off(int(parts[1]) % 4, cur))
            week = (cur + off) % 4
            webapp = None if call.inline_message_id else app_url(uid)
            if _rich[scope]:
                try:
                    with_emoji_fallback(lambda c: safe_edit(
                        call, None, None,
                        rich_html=rich.week_html(group, sched, week, cur,
                                                 custom=c, webapp_url=webapp,
                                                 off=off)),
                        scope)
                    return bot.answer_callback_query(call.id)
                except ApiTelegramException as e:
                    rich_failed(scope, e)
                    log.warning("rich-свод в правке недоступен (%s)", e)
            with_emoji_fallback(lambda c: safe_edit(
                call, render.week_card(group, sched, week, cur, custom=c, off=off),
                kbs.week_keyboard(group, week, webapp, off=off)), scope)
            return bot.answer_callback_query(call.id)

        if action == "grp":                     # список направлений
            # Работает и во вставленной в общий чат карточке: она общая, и
            # переключить её на другую группу — обычное дело, ровно как
            # переключить день. Гонять человека в личку ради этого незачем.
            groups = api.fetch_groups()
            show_prefixes(call, groups, user_ctx(uid)["group"], scope)
            return bot.answer_callback_query(call.id)

        if action == "gp":                      # группы одного направления
            prefix = parts[1]
            groups = api.fetch_groups()
            cur = user_ctx(uid)["group"]
            show_group_list(call, groups, prefix, cur, scope)
            return bot.answer_callback_query(call.id)

        if action == "set":                     # выбор из найденных
            group = parts[1]
            storage.set_group(uid, group, call.from_user.username)
            edit_day(call, group, None, None, shift, scope, uid)
            return bot.answer_callback_query(call.id, f"Группа {group} сохранена")

        if action == "lunch":                   # обед группы → время 3-й пары
            g = user_ctx(uid)["group"]
            if not g:
                return bot.answer_callback_query(call.id, "Сначала выбери группу")
            storage.set_lunch(uid, g, parts[1] if parts[1] in storage.LUNCH_CHOICES else None)
            bot.answer_callback_query(call.id, "Сохранено — время 3-й пары поправлено")
            if call.message:
                return edit_day(call, g, None, None, user_ctx(uid)["shift"], scope, uid)
            return

        if action == "shift":                   # поправка недели
            semestr = ""
            g = user_ctx(uid)["group"]
            if g:
                try:
                    semestr = api.fetch_schedule(g)["semestr"]
                except Exception:
                    pass
            storage.set_shift(uid, int(parts[1]), semestr)
            bot.answer_callback_query(call.id, "Сохранено")
            ctx = user_ctx(uid)
            if ctx["group"] and call.message:
                return edit_day(call, ctx["group"], None, None, ctx["shift"], scope, uid)
            return

        bot.answer_callback_query(call.id)

    except Exception as e:
        if isinstance(e, ApiTelegramException) and is_personal(e):
            log.info("кнопка %s: %s", call.data, e)
        else:
            log.exception("ошибка в кнопке %s", call.data)
        try:
            bot.answer_callback_query(
                call.id, "Не получилось — попробуй ещё раз через минуту", show_alert=True)
        except Exception:                                   # noqa: BLE001
            pass


# ─────────────────────── inline: бот в любом чате ───────────────────────

@bot.inline_handler(func=lambda q: True)
def on_inline(q: types.InlineQuery) -> None:
    query = (q.query or "").strip()
    # Inline срабатывает на каждое нажатие клавиши, поэтому в учёт идёт факт
    # обращения, а не набранный текст, и отдельным видом — чтобы вставки не
    # захлестнули статистику команд.
    if not seen(q.from_user, "inline", throttle=60):
        return bot.answer_inline_query(q.id, [], cache_time=300, is_personal=True)
    ctx = user_ctx(q.from_user.id)

    try:
        groups = api.fetch_groups()
    except Exception:
        groups = []

    if query:
        candidates = api.resolve_group(query, groups)
    elif ctx["group"]:
        candidates = [ctx["group"]]
    else:
        candidates = groups[:INLINE_LIMIT]

    if not candidates:
        return bot.answer_inline_query(
            q.id, [], cache_time=5, is_personal=True,
            switch_pm_text="Выбрать группу в боте", switch_pm_parameter="start")

    # Своя группа всегда первой — за ней приходят чаще всего.
    if ctx["group"] and ctx["group"] in candidates:
        candidates.remove(ctx["group"])
        candidates.insert(0, ctx["group"])

    # На inline-запрос у бота считанные секунды, а каждый несохранённый
    # ответ miet.ru — это ещё секунда-полторы. Поэтому в сеть ходим только
    # за первыми, остальных берём из кеша или пропускаем.
    results, fetched = [], 0
    for i, group in enumerate(candidates[:INLINE_LIMIT * 2]):
        sched = api.cached_schedule(group)
        if sched is None:
            if fetched >= INLINE_FETCH:
                continue
            fetched += 1
        try:
            sem = (sched or api.fetch_schedule(group))["semestr"]
            shift = storage.shift_for(q.from_user.id, sem)
            text, kb, sched, cur = build_day(group, None, None, shift,
                                             webapp=False,
                                             custom=_custom_emoji["inline"])
        except Exception:
            log.warning("inline: расписание %s не загрузилось", group)
            continue
        off, day = today_slot()
        week = (cur + off) % 4
        when = "сегодня" if not off else "понедельник"
        # Слоты, а не записи: подгруппы — одна пара.
        n = len(api.slots_of(sched, week, day))
        closed = api.no_classes(api.date_for(week, day, cur, off=off), sched["semestr"])
        desc = closed or (f"{n} {render.plural(n, 'пара', 'пары', 'пар')} · "
                          f"{api.week_name(week)}" if n else "Пар нет")
        content, markup = None, kb
        if _rich["inline"]:
            try:
                html = build_rich_day(group, None, None, shift,
                                      webapp=False,
                                      custom=_custom_emoji["inline"])[0]
                # Кнопки уже внутри разметки — отдельная клавиатура не нужна.
                content, markup = types.InputRichMessageContent(
                    rich_message=types.InputRichMessage(html=html)), None
            except Exception as e:
                log.warning("rich в inline не собрался (%s)", e)
        if content is None:
            content = types.InputTextMessageContent(
                text, parse_mode="HTML", disable_web_page_preview=True)
        results.append(types.InlineQueryResultArticle(
            id=f"day-{i}-{group}",
            title=f"📅 {group} — {when}",
            description=desc,
            input_message_content=content,
            reply_markup=markup,
        ))
        if len(results) >= INLINE_LIMIT:
            break

    try:
        bot.answer_inline_query(q.id, results, cache_time=60, is_personal=True,
                                switch_pm_text="Настроить группу",
                                switch_pm_parameter="start")
    except ApiTelegramException as e:
        if not _custom_emoji_rejected(e) or not _custom_emoji["inline"]:
            raise
        # Во вставляемых сообщениях премиум-эмодзи разрешены только ботам
        # с именем, купленным на Fragment. Отказ — собираем заново простыми.
        _custom_emoji["inline"] = False
        log.warning("премиум-эмодзи в inline недоступны (нужно имя с Fragment)"
                    " — перехожу на обычные")
        return on_inline(q)


# ─────────────────── ошибка одного — не беда всех ───────────────────

def guarded(fn):
    """
    Не выпускает ошибку обработчика наружу.

    telebot на любое исключение из обработчика останавливает опрос:
    сетевую ошибку или опечатку в одной команде чувствовали ВСЕ — бот
    замолкал на секунды, а при повторах пауза доходила до минуты.
    """
    @functools.wraps(fn)
    def run(update, *args, **kw):
        try:
            return fn(update, *args, **kw)
        except Exception as e:                              # noqa: BLE001
            if isinstance(e, ApiTelegramException) and is_personal(e):
                log.info("%s: %s", fn.__name__, e)
                return None
            log.exception("обработчик %s сорвался", fn.__name__)
            if isinstance(update, types.Message):
                text = ("⚠️ Не получилось — попробуй ещё раз через минуту."
                        if isinstance(e, ApiTelegramException) else SITE_SILENT
                        if fn in SCHEDULE_COMMANDS else
                        "⚠️ Не получилось — попробуй ещё раз через минуту.")
                try:
                    bot.send_message(update.chat.id, text)
                except Exception:                           # noqa: BLE001
                    log.info("и сказать об этом не вышло")
            return None
    return run


SCHEDULE_COMMANDS = {cmd_today, cmd_tomorrow, cmd_week}

for _handlers in (bot.message_handlers, bot.callback_query_handlers,
                  bot.inline_handlers):
    for _h in _handlers:
        _h["function"] = guarded(_h["function"])


# ─────────────────────────── запуск ───────────────────────────

def main() -> None:
    global BOT_USERNAME
    me = bot.get_me()
    BOT_USERNAME = me.username or ""
    # Реферальные ссылки собирает raffle, а имя бота знает только живой
    # процесс: HTTP-API импортировать main не может, круг замкнётся.
    raffle.set_bot_username(BOT_USERNAME)
    try:
        bot.set_my_commands([
            types.BotCommand("today", "Пары на сегодня"),
            types.BotCommand("tomorrow", "Пары на завтра"),
            types.BotCommand("week", "Вся неделя"),
            types.BotCommand("group", "Сменить группу"),
            types.BotCommand("shift", "Поправка недели цикла"),
            types.BotCommand("lunch", "Обед группы — время 3-й пары"),
            types.BotCommand("help", "Как пользоваться"),
            types.BotCommand("fix", "Приложение не открывается"),
            types.BotCommand("support", "Связаться с автором"),
            types.BotCommand("post", "Написать пост в ленту"),
        ])
    except ApiTelegramException as e:
        log.warning("не удалось задать команды: %s", e)

    # Кнопка меню слева от поля ввода ведёт в мини-приложение — и адрес
    # ей нужен с меткой выкладки. Telegram кеширует страницу по адресу и
    # держит её дольше, чем просит HTTP: человек жмёт «Приложение» и
    # видит прошлую выкладку. Ставим при каждом запуске, потому что
    # запуск и происходит после выкладки.
    def point_menu_at_app(_version: str | None = None) -> None:
        """
        Ведёт кнопку меню на свежий адрес приложения.

        Сначала спрашиваем, куда она ведёт сейчас: адрес совпал — не
        трогаем (Telegram не любит частых перестановок), не совпал или
        спросить не вышло — ставим. Зовётся и при запуске, и каждым
        кругом наблюдателя: разовая установка могла не удаться, а
        чинить её иначе было бы некому.
        """
        link = kbs.webapp_link(WEBAPP_URL)
        try:
            now = bot.get_chat_menu_button()
            if getattr(getattr(now, "web_app", None), "url", None) == link:
                return
        except ApiTelegramException as e:
            log.info("не спросил про кнопку меню: %s", e)
        try:
            bot.set_chat_menu_button(menu_button=types.MenuButtonWebApp(
                type="web_app", text="Приложение",
                web_app=types.WebAppInfo(url=link)))
            log.info("кнопка меню ведёт на %s", link)
        except ApiTelegramException as e:
            log.warning("не удалось обновить кнопку меню: %s", e)

    if WEBAPP_URL:
        point_menu_at_app()
        # Клиент выкладывается отдельно от бота, и раньше ради новой
        # метки приходилось перезапускать контейнер — то есть ронять
        # бота на пару минут из-за правки цвета кнопки. Теперь он сам
        # замечает выкладку и переставляет ссылку.
        webapp_watch.run_in_background(WEBAPP_URL, point_menu_at_app,
                                       repoint_mirror_users)

    # HTTP-API для мини-приложения: приём событий и админка. Отдельным
    # потоком в том же процессе — база у них общая, и разносить их по
    # процессам значило бы делить одну SQLite между контейнерами.
    # Серверная часть не умеет писать в Telegram сама и не должна: импорт
    # main из api замкнул бы круг. Отдаём ей отправку сообщений здесь.
    # Приложение само сообщает, какой вход у человека работает.
    web.on_entry = point_menu_for
    notify.bind(lambda uid, text: bot.send_message(
        uid, text, disable_web_page_preview=True))
    notify.bind_rich(lambda uid, html: bot.send_rich_message(
        uid, types.InputRichMessage(html=html)))

    # Отметка о запуске: по ней потом видно, поднимался ли контейнер в
    # ту минуту, когда у человека «не открылось приложение».
    uptime.note_start()

    web.serve_in_background()
    if not web.admin_ids():
        log.warning("ADMIN_IDS не задан — админка не откроется никому")

    # Кеш расписания после перезапуска пуст, и первый вопрос каждого
    # упирается в сеть. Прогреваем самые ходовые группы — это секунды.
    try:
        api.warm_up(storage.popular_groups())
    except Exception:                                   # noqa: BLE001
        log.exception("прогрев расписания не запустился")

    # Новости с miet.ru бот тянет сам: data/app.json обновляется только
    # при пересборке руками, а лента должна пополняться без выкладок.
    news_feed.run_in_background()

    # Справочник преподавателей и аудиторий: обход всех групп раз в сутки.
    # Стартует с задержкой — сначала должен подняться опрос Telegram.
    directory.run_in_background()

    # Картинки, сохранённые до того, как размеры стали частью имени:
    # без них лента прыгает на подгрузке, а это как раз старые записи,
    # которые листают каждый день.
    try:
        mediastore.backfill()
    except Exception:                                   # noqa: BLE001
        log.exception("размеры картинок не дописались")

    # Утренняя карточка дня — тем, кто её попросил. Отправку отдаём
    # сюда: модуль рассылки не должен знать про Telegram, иначе его не
    # прогнать в проверках.
    def morning_rich(uid: int, html: str) -> bool:
        if not _rich["direct"]:
            return False
        try:
            bot.send_rich_message(uid, types.InputRichMessage(html=html))
            return True
        except ApiTelegramException as e:
            if e.error_code == 403 or "chat not found" in str(e).lower():
                raise morning.Gone(str(e))
            log.info("утренняя таблица %s не ушла: %s", uid, e)
            return False

    def morning_plain(uid: int, text: str) -> bool:
        try:
            bot.send_message(uid, text, disable_web_page_preview=True)
            return True
        except ApiTelegramException as e:
            if e.error_code == 403 or "chat not found" in str(e).lower():
                raise morning.Gone(str(e))
            log.info("утреннее письмо %s не ушло: %s", uid, e)
            return False

    morning.run_in_background(morning_rich, morning_plain,
                              webapp_url=WEBAPP_URL or None,
                              url_for=app_url)

    # Объявления преподавателей в ОРИОКС: единственное место, где лежит
    # текст домашнего задания. Экран «Учёба» показывает их тому, кто
    # зашёл, а сторож — говорит сам, когда преподаватель что-то написал.
    orioks_watch.run_in_background()

    log.info("Бот @%s запущен", BOT_USERNAME)
    if WEBAPP_URL:
        log.info("Мини-приложение: %s", WEBAPP_URL)
    else:
        log.info("WEBAPP_URL не задан — кнопки приложения не будет")
    if not me.supports_inline_queries:
        log.warning("Inline-режим выключен — включи у @BotFather: /setinline")
    if os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY"):
        log.info("Соединение идёт через прокси — окно опроса укорочено")

    # Длинный опрос держит соединение открытым, пока Telegram молчит. Прокси
    # такие «висящие» соединения обычно рвёт секунд через тридцать, и в лог
    # сыпется полотно трейсбеков на ровном месте. Окно в 20 секунд короче
    # этого порога, так что до обрыва дело не доходит.
    bot.infinity_polling(skip_pending=True, timeout=20,
                         long_polling_timeout=20,
                         logger_level=logging.WARNING)


if __name__ == "__main__":
    main()
