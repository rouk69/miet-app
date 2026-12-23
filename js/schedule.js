// Расписание — живое, но добывается тремя путями подряд.
//
// Сначала своя копия в телефоне (сутки), потом сервер бота: у него есть
// кеш, он ближе к институту и отвечает мгновенно. Только если и он
// молчит — идём на miet.ru сами (он отдаёт Access-Control-Allow-Origin,
// поэтому запрос из браузера возможен), а совсем в конце достаём
// сохранённое, даже просроченное.
//
// Порядок именно такой, потому что сайт института отвечает не всем и не
// всегда: с части мобильных сетей он недоступен вовсе, и это выглядело
// как ошибка приложения.

import { API_BASE, apiBase } from './config.js';
import { settings, save } from './store.js';
import { post, get, account, canTalk } from './api.js';

const API = 'https://miet.ru/schedule/data';
const CACHE_KEY = g => `miet-sched:${g}`;
const TTL = 24 * 60 * 60 * 1000;

export const DAY_NAMES = ['', 'Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота'];
export const DAY_SHORT = ['', 'Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб'];

/**
 * Недели цикла так, как их зовёт официальное расписание miet.ru
 * (weekText в его сборке): 0 — «1-й числитель», 1 — «1-й знаменатель»,
 * 2 — «2-й числитель», 3 — «2-й знаменатель». Студенты ориентируются
 * по этим словам, а не по номеру 1..4.
 */
export const WEEK_NAMES = ['1-й числитель', '1-й знаменатель', '2-й числитель', '2-й знаменатель'];
export const weekName = w => WEEK_NAMES[((w % 4) + 4) % 4];

/** Короткие подписи для переключателя: полные в четыре ячейки не влезают. */
export const WEEK_SHORT = [['1-й', 'числ.'], ['1-й', 'знам.'], ['2-й', 'числ.'], ['2-й', 'знам.']];

const MONTHS_GEN = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля',
  'августа', 'сентября', 'октября', 'ноября', 'декабря'];
const MONTHS_SHORT = ['янв.', 'февр.', 'марта', 'апр.', 'мая', 'июня', 'июля',
  'авг.', 'сент.', 'окт.', 'нояб.', 'дек.'];

/** «21–26 сентября» или «28 сент. – 3 окт.» — учебная неделя с понедельника по субботу. */
export function weekRange(monday) {
  const sat = new Date(monday);
  sat.setDate(sat.getDate() + 5);
  if (sat.getMonth() === monday.getMonth()) {
    return `${monday.getDate()}–${sat.getDate()} ${MONTHS_GEN[sat.getMonth()]}`;
  }
  return `${monday.getDate()} ${MONTHS_SHORT[monday.getMonth()]} – ${sat.getDate()} ${MONTHS_SHORT[sat.getMonth()]}`;
}

/** Номер учебной недели семестра (1, 2, …) для даты; до начала семестра — 0. */
export function studyWeek(date, semestr) {
  const start = mondayOf(semesterStart(semestr));
  const n = Math.round((mondayOf(date) - start) / (7 * 86400000)) + 1;
  return Math.max(0, n);
}

/**
 * Через сколько недель ближайшая неделя цикла `w`, если сейчас `cur`: 0..3.
 * Нажимая «1-й числ.», человек хочет ближайший, а не прошедший.
 */
export const aheadTo = (w, cur) => (((w - cur) % 4) + 4) % 4;

/** Ставит дату на понедельник её недели (воскресенье относим к прошедшей). */
export function mondayOf(date) {
  const d = new Date(date.getFullYear(), date.getMonth(), date.getDate());
  const shift = (d.getDay() + 6) % 7;   // Пн=0 … Вс=6
  d.setDate(d.getDate() - shift);
  return d;
}

/**
 * Начало семестра по строке вида «Осенний семестр 2026/2027».
 * Осенний считаем с 1 сентября, весенний — с 9 февраля.
 */
export function semesterStart(semestr) {
  const m = /(\d{4})\s*\/\s*(\d{4})/.exec(semestr || '');
  const autumn = /осен/i.test(semestr || '');
  const now = new Date();
  if (!m) {
    return autumn || now.getMonth() >= 7
      ? new Date(now.getFullYear(), 8, 1)
      : new Date(now.getFullYear(), 1, 9);
  }
  return autumn
    ? new Date(+m[1], 8, 1)
    : new Date(+m[2], 1, 9);
}

/**
 * Номер недели в четырёхнедельном цикле МИЭТ (0..3).
 * Вычисляем от начала семестра; если у деканата счёт разошёлся,
 * пользователь поправляет сдвигом в профиле.
 */
export function weekOfCycle(date, semestr, shift = 0) {
  const start = mondayOf(semesterStart(semestr));
  const cur = mondayOf(date);
  const weeks = Math.round((cur - start) / (7 * 86400000));
  return (((weeks + shift) % 4) + 4) % 4;
}

// Нерабочие праздничные дни (ст. 112 ТК): «месяц-день» → название.
const HOLIDAYS = {
  '2-23': 'День защитника Отечества', '3-8': 'Международный женский день',
  '5-1': 'Праздник Весны и Труда', '5-9': 'День Победы',
  '6-12': 'День России', '11-4': 'День народного единства',
};
for (let d = 1; d <= 8; d++) HOLIDAYS[`1-${d}`] = 'Новогодние каникулы';
// Перенесённые постановлением правительства — их не вычислить.
const MOVED_DAYS_OFF = { '2026-12-31': 'Новогодние каникулы' };

/**
 * Почему в этот день пар нет, хотя сетка их показывает. '' — учёба.
 *
 * miet.ru отдаёт сетку без дат: 1 января и в сессию она та же, что в
 * октябре. Порт no_classes из bot/schedule_api.py — держать одинаковыми,
 * check_app сверяет их по дням.
 */
export function noClasses(date, semestr) {
  const d = new Date(date.getFullYear(), date.getMonth(), date.getDate());
  const key = x => `${x.getMonth() + 1}-${x.getDate()}`;
  let name = HOLIDAYS[key(d)] || MOVED_DAYS_OFF[`${d.getFullYear()}-${key(d)}`];
  if (!name && d.getDay() === 1) {
    // Праздник выпал на воскресенье — выходной переезжает на понедельник.
    const eve = new Date(d.getFullYear(), d.getMonth(), d.getDate() - 1);
    if (eve.getMonth() !== 0) name = HOLIDAYS[key(eve)];
  }
  if (name) return `${name} — пар обычно нет`;

  if (!/\d{4}\s*\/\s*\d{4}/.test(semestr || '')) return '';
  const start = semesterStart(semestr);
  const end = start.getMonth() === 8
    ? new Date(start.getFullYear() + 1, 0, 1) : new Date(start.getFullYear(), 6, 1);
  if (d < mondayOf(start)) return 'Семестр ещё не начался';
  if (d >= end) return 'Семестр закончился — экзамены смотри на miet.ru';
  return '';
}

/**
 * На каком дне открываться: { off — сдвиг недели, day }. В воскресенье —
 * ближайший понедельник, то есть уже следующей недели, а не прошедший.
 */
export function nearestDay(now = new Date()) {
  const day = ((now.getDay() + 6) % 7) + 1;
  return day <= 6 ? { off: 0, day } : { off: 1, day: 1 };
}

/** Разбирает «[ФТД] [ДСТ] Быстрые алгоритмы [Лек]» на части. */
export function parseSubject(raw) {
  let name = String(raw || '').trim();
  const flags = [];
  let kind = '';
  name = name.replace(/\[(ФТД|ДСТ|ФАК)\]/gi, (_, f) => { flags.push(f.toUpperCase()); return ''; });
  name = name.replace(/\[([^\]]+)\]\s*$/, (_, k) => { kind = k.trim(); return ''; });
  name = name.replace(/\s{2,}/g, ' ').trim();
  const low = kind.toLowerCase();
  const cls = low.startsWith('лек') ? 'lek'
    : low.startsWith('пр') ? 'pr'
      : low.startsWith('лаб') ? 'lab' : 'oth';
  const full = { lek: 'Лекция', pr: 'Практика', lab: 'Лабораторная' }[cls] || kind;
  return { name, kind: full, cls, flags };
}

const hhmm = iso => (String(iso || '').match(/T(\d{2}:\d{2})/) || [, ''])[1];

/** «Осенний семестр 2026/2027» → «осень 2026/27» — чтобы влезало в подзаголовок. */
export function shortSemestr(s) {
  const m = /(\d{4})\s*\/\s*(\d{4})/.exec(s || '');
  const season = /осен/i.test(s || '') ? 'осень' : /весен/i.test(s || '') ? 'весна' : '';
  if (!m) return season || s || '';
  return `${season} ${m[1]}/${m[2].slice(2)}`.trim();
}

/** Приводит ответ API к плоскому виду, удобному для экрана. */
function normalize(json) {
  const times = (json.Times || []).map(t => ({
    code: t.Code,
    label: t.Time,
    from: hhmm(t.TimeFrom),
    to: hhmm(t.TimeTo),
  }));
  const lessons = (json.Data || []).map(d => {
    const s = parseSubject(d.Class?.Name);
    return {
      day: d.Day,                 // 1..6 — Пн..Сб
      week: d.DayNumber,          // 0..3 — неделя цикла
      pair: d.Time?.Code,
      from: hhmm(d.Time?.TimeFrom),
      to: hhmm(d.Time?.TimeTo),
      subject: s.name,
      kind: s.kind,
      kindCls: s.cls,
      flags: s.flags,
      teacher: d.Class?.TeacherFull || d.Class?.Teacher || '',
      teacherShort: d.Class?.Teacher || '',
      room: d.Room?.Name || '',
      group: d.Group?.Name || '',
    };
  });
  lessons.sort((a, b) => a.day - b.day || a.pair - b.pair);
  return { semestr: json.Semestr || '', times, lessons };
}

/** Сохранённая копия расписания: {at, data} или null. */
function saved(group) {
  try {
    const hit = JSON.parse(localStorage.getItem(CACHE_KEY(group)) || 'null');
    return hit && hit.data ? hit : null;
  } catch {
    return null;                       // копия побилась — считаем, что её нет
  }
}

/**
 * Расписание с сервера бота: у него есть кеш и он ближе к институту.
 *
 * Пустая строка вместо адреса означает, что серверная часть выключена
 * (обычный браузер вне Telegram) — тогда этот путь просто пропускается.
 */
async function fromBot(group) {
  if (!API_BASE) return null;
  const ok = data => (data && data.ready && Array.isArray(data.lessons) ? data : null);
  const path = `/api/schedule?group=${encodeURIComponent(group)}`;
  // Внутри Telegram — общим запросом: он сам перебирает дороги (прямая,
  // зеркало), если в этой сети одна из них закрыта.
  if (canTalk) {
    try { return ok(await get(path, { timeout: 8000, retries: 0 })); } catch { return null; }
  }
  const stop = new AbortController();
  const bell = setTimeout(() => stop.abort(), 8000);
  try {
    const res = await fetch(apiBase() + path, { signal: stop.signal, headers: initDataHeader() });
    return res.ok ? ok(await res.json()) : null;
  } catch {
    return null;                        // молчит — пойдём на miet.ru сами
  } finally {
    clearTimeout(bell);
  }
}

/** Заголовок с подписью Telegram, если мы внутри него. */
function initDataHeader() {
  const raw = window.Telegram?.WebApp?.initData || '';
  return raw ? { 'X-Init-Data': raw } : {};
}

/** Расписание прямо с miet.ru — как ходило приложение до сих пор. */
async function fromSite(group) {
  const res = await fetch(`${API}?group=${encodeURIComponent(group)}`,
    { cache: 'no-cache' });
  if (!res.ok) throw new Error(`miet.ru ответил ${res.status}`);
  return normalize(await res.json());
}

// Почему второй запрос уходит с задержкой, а не сразу: обычно хватает
// первого, и дёргать сайт института за каждым расписанием незачем. Но
// ждать его молчание целиком — значит ставить человека в очередь к
// чужому серверу, поэтому через полторы секунды стартует второй путь.
const HEDGE_AFTER = 1200;

// Причина последнего отказа — её показывает плашка «сохранённое».
let lastWhy = '';

const wait = ms => new Promise(done => setTimeout(done, ms));

/**
 * Два источника наперегонки: чей ответ пришёл первым, тот и берём.
 *
 * Раньше они шли по очереди, и молчащий бот (например, он как раз
 * перезапускается после выкладки) означал восемь секунд ожидания перед
 * тем, как приложение вообще попробует miet.ru. Теперь худший случай —
 * это время ответа того, кто жив.
 */
async function race(group) {
  lastWhy = '';
  const attempts = [
    fromBot(group).catch(() => null),
    wait(HEDGE_AFTER).then(() => fromSite(group).catch(e => {
      lastWhy = e.message;
      return null;
    })),
  ];

  return firstOk(attempts);
}

/**
 * Первый непустой ответ из нескольких.
 *
 * Своими руками, а не Promise.any: тот появился в 2021-м, а мини-апп
 * открывают и на старых телефонах — там его просто нет, и приложение
 * упало бы на ровном месте.
 */
function firstOk(promises) {
  return new Promise(resolve => {
    let left = promises.length;
    const miss = () => { if (--left === 0) resolve(null); };
    promises.forEach(p => p.then(v => (v ? resolve(v) : miss()), miss));
  });
}

/**
 * Загружает расписание группы. force=true обходит свежую копию.
 *
 * Порядок такой: свежая копия в телефоне → сервер бота (у него кеш и он
 * отвечает мгновенно) → miet.ru напрямую → любая копия, даже
 * просроченная. Сайт института отвечает не всем и не всегда: с части
 * мобильных сетей он недоступен вовсе, и раньше это означало ошибку
 * вместо расписания.
 */
// Запросы, которые уже в пути: группа → обещание. Нужны, потому что
// расписание просят двое сразу — приложение при старте (чтобы не ждать
// справочник) и экран, который его рисует. Без этого выходило бы два
// одинаковых запроса и две записи в хранилище.
const inFlight = new Map();

export function fetchSchedule(group, { force = false } = {}) {
  const key = `${group}|${force ? 'force' : ''}`;
  const going = inFlight.get(key);
  if (going) return going;
  const started = load(group, force).finally(() => inFlight.delete(key));
  inFlight.set(key, started);
  return started;
}

/**
 * Поправка недели живёт один семестр: в новом цикл начинается заново, и
 * осенний сдвиг весной показывал бы чужую неделю. У бота то же правило —
 * storage.shift_for.
 */
function dropOldShift(group, semestr) {
  if (!settings.weekShift || !semestr || group !== settings.group) return;
  if (!settings.weekShiftSem) save({ weekShiftSem: semestr });
  else if (settings.weekShiftSem !== semestr) save({ weekShift: 0, weekShiftSem: '' });
}

async function load(group, force) {
  const cacheKey = CACHE_KEY(group);
  const copy = saved(group);
  if (!force && copy && Date.now() - copy.at < TTL) {
    dropOldShift(group, copy.data.semestr);
    return withLunch({ ...copy.data, cached: true }, lunchOf(group));
  }

  const data = await race(group);

  if (data) {
    dropOldShift(group, data.semestr);
    try {
      localStorage.setItem(cacheKey, JSON.stringify({ at: Date.now(), data }));
    } catch { /* переполнение хранилища — работаем без копии */ }
    return withLunch({ ...data, cached: false }, lunchOf(group));
  }

  if (copy) {
    console.warn('расписание не обновилось, показываю сохранённое');
    return withLunch({ ...copy.data, cached: true, stale: true, why: lastWhy }, lunchOf(group));
  }

  // Показывать нечего. Сообщение делаем человеческим: «Failed to fetch»
  // ничего не объясняет тому, кто просто открыл приложение.
  throw new Error(navigator.onLine === false
    ? 'Нет сети — расписание берётся с miet.ru'
    : `Расписание не пришло (${lastWhy || 'оба источника молчат'})`);
}

/**
 * Третья пара и обед.
 *
 * Обед в МИЭТ — 40 минут, и начинается он либо после 2-й пары (11:50),
 * либо после 3-й (13:20) — так в справочнике первокурсника
 * (privet-miet.ru/faq). Значит, у 3-й пары два времени: 12:00–13:20 или
 * 12:30–13:50, а 4-я в обоих случаях с 14:00. Сайт МИЭТ отдаёт всем
 * 12:00 и не говорит, у какой группы какой обед, — его выбирает человек.
 * Не выбрал — показываем время сайта с пометкой «или 12:30».
 */
export const LUNCH_THIRD = { after3: ['12:00', '13:20'], after2: ['12:30', '13:50'] };

export function withLunch(sched, lunch) {
  if (!sched || !Array.isArray(sched.lessons)) return sched;
  const t = LUNCH_THIRD[lunch] || null;
  // Правим только то, что пришло во времени сайта: чужое время не трогаем.
  const fix = l => (l.pair === 3 && l.from === '12:00'
    ? { ...l, ...(t ? { from: t[0], to: t[1] } : { altFrom: '12:30' }) } : l);
  return {
    ...sched,
    lessons: sched.lessons.map(fix),
    times: (sched.times || []).map(x => (x.code === 3 && t && x.from === '12:00'
      ? { ...x, from: t[0], to: t[1] } : x)),
    lunch: t ? lunch : null,
  };
}

const lunchOf = group => (settings.lunch || {})[group] || null;

/**
 * Выбрать обед группы — и там, и в боте: выбор хранится на сервере и
 * общий. `lunch` — 'after2' | 'after3' | null («не знаю»).
 */
export function setLunch(group, lunch) {
  const next = { ...(settings.lunch || {}) };
  if (lunch) next[group] = lunch; else delete next[group];
  save({ lunch: next });
  post('/api/lunch', { group, lunch }).catch(() => { /* офлайн — останется локально */ });
}

/**
 * После ответа сервера: выбор могли сделать в боте. Первый раз ещё и
 * отдаём серверу то, что человек успел выбрать в приложении до появления
 * общего выбора, — иначе он бы молча пропал. Дальше главный — сервер.
 */
export function syncLunch() {
  if (!account.loaded || !account.lunch) return;
  const server = account.lunch;
  if (!settings.lunchSynced) {
    const local = settings.lunch || {};
    for (const [g, l] of Object.entries(local)) {
      if (!(g in server)) {
        server[g] = l;
        post('/api/lunch', { group: g, lunch: l }).catch(() => {});
      }
    }
  }
  save({ lunch: { ...server }, lunchSynced: true });
}

/** Все записи расписания на конкретный день конкретной недели цикла. */
export const lessonsOf = (sched, week, day) =>
  (sched?.lessons || []).filter(l => l.week === week && l.day === day);

/**
 * Пары дня — по одной на слот звонков.
 *
 * В одном слоте у группы может стоять несколько занятий: язык и
 * физкультура делятся на подгруппы, и МИЭТ отдаёт их отдельными записями
 * с одинаковым временем. Без сборки они выглядели бы как две пары подряд
 * с одним и тем же временем, а счётчик показывал бы на одну больше.
 */
export function slotsOf(sched, week, day) {
  const byPair = new Map();
  for (const l of lessonsOf(sched, week, day)) {
    if (!byPair.has(l.pair)) {
      byPair.set(l.pair, { pair: l.pair, from: l.from, to: l.to, altFrom: l.altFrom, entries: [] });
    }
    byPair.get(l.pair).entries.push(l);
  }
  return [...byPair.values()]
    .sort((a, b) => (a.pair || 0) - (b.pair || 0))
    .map(s => {
      const first = s.entries[0];
      // Обычно подгруппы — один предмет у разных преподавателей. Если
      // предметы разные, общего названия у слота быть не может.
      const sameSubject = new Set(s.entries.map(e => e.subject)).size === 1;
      return {
        ...s,
        sameSubject,
        split: s.entries.length > 1,
        subject: sameSubject ? first.subject : '',
        kind: sameSubject ? first.kind : '',
        kindCls: sameSubject ? first.kindCls : 'oth',
        flags: sameSubject ? first.flags : [],
      };
    });
}

/**
 * Окна между парами: где в дне пропущен слот звонков.
 *
 * Студент планирует день не парами, а промежутками: «после второй окно
 * до четвёртой» — это полтора часа, за которые успеваешь доехать,
 * поесть или доделать лабу. В расписании окно видно только дыркой в
 * номерах пар, и её приходилось замечать самому, сверяя время конца
 * одной строки с началом следующей.
 *
 * Тот же расчёт есть у бота (`schedule_api.gaps_of`) — они порты друг
 * друга, и меняться должны вместе.
 */
export function gapsOf(slots) {
  const out = [];
  for (let i = 0; i + 1 < slots.length; i++) {
    const before = slots[i];
    const after = slots[i + 1];
    const missed = (after.pair || 0) - (before.pair || 0) - 1;
    if (missed <= 0) continue;
    out.push({
      after: before.pair,
      before: after.pair,
      pairs: missed,
      from: before.to || '',
      to: after.from || '',
      minutes: minutesBetween(before.to, after.from),
    });
  }
  return out;
}

function minutesBetween(start, end) {
  const mins = t => {
    const m = /^(\d{1,2}):(\d{2})$/.exec(String(t || ''));
    return m ? +m[1] * 60 + +m[2] : null;
  };
  const a = mins(start);
  const b = mins(end);
  return a !== null && b !== null && b > a ? b - a : 0;
}

/** «100» → «1 ч 40 мин»: человек считает окно часами, а не минутами. */
export function humanGap(minutes) {
  const m = Math.max(0, Math.round(minutes || 0));
  if (!m) return '';
  const h = Math.floor(m / 60);
  const rest = m % 60;
  if (!h) return `${rest} мин`;
  return rest ? `${h} ч ${rest} мин` : `${h} ч`;
}

/** Сколько пар в каждый день выбранной недели — для точек под датами. */
export function dayCounts(sched, week) {
  const seen = [0, 1, 2, 3, 4, 5, 6].map(() => new Set());
  for (const l of sched?.lessons || []) {
    if (l.week === week && l.day >= 1 && l.day <= 6) seen[l.day].add(l.pair);
  }
  return seen.map(s => s.size);
}

const minutes = t => {
  const [h, m] = String(t || '0:0').split(':').map(Number);
  return h * 60 + m;
};

/**
 * Текущая и следующая пара на сегодня. Возвращает { current, next, progress }.
 * progress — доля прошедшего времени текущей пары (0..1).
 */
export function nowState(sched, week, now = new Date()) {
  const day = ((now.getDay() + 6) % 7) + 1;      // 1..7, где 7 — воскресенье
  if (day > 6 || noClasses(now, sched?.semestr)) {
    return { current: null, next: null, progress: 0, day, today: [] };
  }
  const today = lessonsOf(sched, week, day);
  const mins = now.getHours() * 60 + now.getMinutes();
  let current = null, next = null, progress = 0;
  for (const l of today) {
    const a = minutes(l.from), b = minutes(l.to);
    if (mins >= a && mins < b) {
      current = l;
      progress = (mins - a) / (b - a);
    } else if (mins < a && !next) {
      next = l;
    }
  }
  return { current, next, progress, day, today };
}

/** Дата понедельника текущей недели + смещение дня (для полосы дат). */
export function weekDates(base = new Date()) {
  const mon = mondayOf(base);
  return Array.from({ length: 6 }, (_, i) => {
    const d = new Date(mon);
    d.setDate(mon.getDate() + i);
    return d;
  });
}
