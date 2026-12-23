// «Учёба»: всё из ОРИОКС — дела со сроками, успеваемость, сдача работ.
// Раньше раздел звался «Задания», но вырос из этого имени.
//
// Дела — список, а не выгрузка данных.
//
// Первая версия показывала всё подряд, сгруппированное по предметам, и
// была нечитаемой: у студента шесть-восемь дисциплин по пять-десять
// контрольных мероприятий в каждой, то есть полсотни строк, в которых
// не видно главного — что делать в ближайшие дни.
//
// Поэтому здесь один список, отсортированный по сроку и разбитый на
// «просрочено / эта неделя / следующая / потом». Предмет крупно, тип
// задания мелко: человек ищет глазами «Матанализ», а не «ДЗ №2».
// Сданное убрано вниз и свёрнуто — оно уже не дело.

import { subjectLook, subjectArt } from '../subjects.js';
import { icon } from '../icons.js';
import { esc, emptyState, toast, sheet, toggle } from '../ui.js';
import { get, post, account, canTalk } from '../api.js';
import { settings } from '../store.js';
import { fetchSchedule, semesterStart, mondayOf, weekOfCycle }
  from '../schedule.js';
import { refresh } from '../router.js';
import { hapticNotify, haptic, confirmDialog, openLink } from '../tg.js';
import { screen } from './common.js';
import { GRADES } from './tools.js';

const MONTHS = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
  'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря'];

const WEEKDAYS = ['вс', 'пн', 'вт', 'ср', 'чт', 'пт', 'сб'];

/**
 * Понедельник учебной недели N.
 *
 * Считать от самой даты начала семестра нельзя: 1 сентября бывает
 * вторником, и тогда вторая неделя съезжала на день вперёд — ОРИОКС
 * показывал вторую, а приложение считало её концом четырнадцатое.
 * Недели везде начинаются с понедельника, и здесь тоже.
 */
export function weekMonday(start, week) {
  if (!start || !week) return null;
  const d = mondayOf(start);
  d.setDate(d.getDate() + (week - 1) * 7);
  return d;
}

/** Конец учебной недели N — крайний срок, если пары найти не удалось. */
function dueDate(start, week) {
  const d = weekMonday(start, week);
  if (d) d.setDate(d.getDate() + 6);
  return d;
}

// Тип мероприятия ОРИОКС → тип пары в расписании. Лабораторную сдают
// на лабораторной, контрольную пишут на практике: это не догадка, а
// то, как устроено занятие.
const KIND_TO_CLASS = [
  [/лаборатор/i, 'lab'],
  [/практич|контрольн|коллоквиум|тест|семинар|деловая игра|кейс/i, 'pr'],
  [/лекц/i, 'lek'],
];

/** Слова названия, по которым предмет узнаётся в другом источнике. */
export function subjectKey(name) {
  return String(name || '').toLowerCase()
    .replace(/[«»"'()]/g, ' ')
    .split(/[\s.,;:—–-]+/)
    .filter(w => w.length >= 5)
    .slice(0, 2)
    .join(' ');
}

/**
 * День пары, на которой это мероприятие сдают.
 *
 * ОРИОКС знает только номер недели, а человек живёт днями: «лаба на
 * второй неделе» и «лаба завтра» — про одно и то же, но понятно
 * второе. Ищем в расписании пару нужного предмета и вида на этой
 * неделе; если их несколько, берём последнюю — крайний срок.
 */
export function lessonDay(sched, start, event, discipline, shift) {
  if (!sched || !start || !event.week) return null;
  const monday = weekMonday(start, event.week);
  if (!monday) return null;

  const cycle = weekOfCycle(monday, sched.semestr, shift);
  const want = (KIND_TO_CLASS.find(([re]) => re.test(event.type || '')) || [])[1];
  const key = subjectKey(discipline);
  if (!key) return null;

  const sameWeek = (sched.lessons || []).filter(
    l => l.week === cycle && subjectKey(l.subject) === key);
  const exact = want ? sameWeek.filter(l => l.kindCls === want) : [];
  // Копия перед сортировкой: pop() опустошал сам массив, и «нашли
  // именно лабораторную» превращалось в «нашли хоть что-нибудь»
  // ровно в тот момент, когда это проверялось.
  const found = (exact.length ? exact : sameWeek).slice()
    .sort((a, b) => a.day - b.day || a.pair - b.pair).pop();
  if (!found) return null;

  const d = new Date(monday.getTime());
  d.setDate(d.getDate() + found.day - 1);
  return { date: d, lesson: found, exact: exact.length > 0 };
}

const humanDate = d =>
  d ? `${d.getDate()} ${MONTHS[d.getMonth()]}, ${WEEKDAYS[d.getDay()]}` : '';

function daysLeft(due) {
  if (!due) return null;
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  return Math.round((due - today) / 86400000);
}

/**
 * Название задания у ОРИОКС бывает кодом: «dz.1», «КТ.2», иногда пустым.
 * Человеку нужен смысл, поэтому главным делаем тип («Домашнее задание»),
 * а код показываем рядом — по нему задание ищут уже в самом ОРИОКС.
 */
function titleOf(t) {
  const name = (t.name || '').trim();
  const type = (t.type || '').trim();
  const looksLikeCode = name.length <= 6 || /^[a-zA-Z.\d\s]+$/.test(name);
  if (type && looksLikeCode) return { main: type, note: name };
  return { main: name || type || 'Задание', note: type === name ? '' : type };
}

// Виды работ для фильтра. Ключ — то, что ищем в типе мероприятия;
// у ОРИОКС названия длинные («Большое домашнее задание»), поэтому
// сравниваем по куску, а не целиком.
const KINDS = [
  { id: 'all', label: 'Всё', match: () => true },
  { id: 'hw', label: 'Домашние', match: t => /домашн|индивидуал|расчет|расчёт|курсов|реферат/i.test(t) },
  { id: 'lab', label: 'Лабы', match: t => /лаборатор/i.test(t) },
  { id: 'test', label: 'Контрольные', match: t => /контрольн|тест|коллоквиум|самостоятельн/i.test(t) },
];

// Группы по срочности. Порядок здесь же задаёт порядок на экране.
const BUCKETS = [
  { id: 'late', title: 'Просрочено', note: 'Срок уже прошёл' },
  { id: 'now', title: 'На этой неделе', note: '' },
  { id: 'next', title: 'На следующей неделе', note: '' },
  { id: 'later', title: 'Потом', note: '' },
  { id: 'nodate', title: 'Без срока', note: 'ОРИОКС не указал неделю' },
];

function bucketOf(left) {
  if (left === null) return 'nodate';
  if (left < 0) return 'late';
  if (left <= 7) return 'now';
  if (left <= 14) return 'next';
  return 'later';
}

function leftLabel(left) {
  if (left === null) return '';
  if (left < 0) return `${-left} дн назад`;
  if (left === 0) return 'сегодня';
  if (left === 1) return 'завтра';
  if (left < 7) return `через ${left} дн`;
  return `через ${Math.round(left / 7)} нед`;
}

const taskRow = t => `
  <div class="todo ${t.bucket}">
    <div class="todo-main">
      <div class="todo-subject">${esc(t.subject)}</div>
      <div class="todo-what">
        ${esc(t.title.main)}${t.title.note ? ` · ${esc(t.title.note)}` : ''}
      </div>
      ${t.materials && t.materials.length ? `
        <button class="todo-files" data-files="${t.idx}">
          ${icon('fileText', 14)}
          ${t.materials.length === 1 ? 'Файл задания'
            : `Файлов: ${t.materials.length}`}
        </button>` : ''}
    </div>
    <div class="todo-side">
      <div class="todo-when">${esc(t.due ? humanDate(t.due) : `${t.week || '?'} нед`)}</div>
      <div class="todo-left">
        ${esc(leftLabel(t.left))}${t.max_grade ? ` · ${t.max_grade} б.` : ''}
      </div>
      ${t.lesson ? `<div class="todo-lesson">
        ${esc(t.lesson.from || '')}${t.lesson.room ? ` · ${esc(t.lesson.room)}` : ''}
      </div>` : ''}
    </div>
  </div>`;

// Значок предмета. Читать название дисциплины целиком в списке никто
// не будет — глаз цепляется за цвет и форму, и уже по ним объявление
// находится среди других.
// Таблица предметов переехала в `js/subjects.js`: тот же предмет обязан
// выглядеть одинаково и в расписании, и здесь, а две таблицы разошлись
// бы на первом же новом предмете. Реэкспорт нужен проверкам клиента,
// которые гоняют подбор значка через этот модуль.
export { subjectLook };

/** Дата ОРИОКС «03.09.2026 15:05» — в то, как о ней говорят вслух. */
export function newsDate(raw) {
  const m = /^(\d{2})\.(\d{2})\.(\d{4})(?:\s+(\d{2}):(\d{2}))?/.exec(raw || '');
  if (!m) return { text: raw || '', fresh: false };
  const [, d, mo, y, hh, mm] = m;
  const when = new Date(+y, +mo - 1, +d, +(hh || 0), +(mm || 0));
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const days = Math.round((today - new Date(+y, +mo - 1, +d)) / 86400000);
  const clock = hh ? `${hh}:${mm}` : '';
  if (days === 0) return { text: clock ? `сегодня, ${clock}` : 'сегодня', fresh: true };
  if (days === 1) return { text: 'вчера', fresh: true };
  if (days > 1 && days < 7) return { text: `${days} дн. назад`, fresh: days <= 2 };
  return { text: `${+d} ${MONTHS[+mo - 1]}`, fresh: false, when };
}

const newsRow = n => {
  const look = subjectLook(n.discipline);
  const date = newsDate(n.date);
  return `
  <button class="notice-card tone-${look.tone}" data-news="${esc(n.href)}">
    <div class="notice-badge">${subjectArt(look.glyph, 20)}</div>
    <div class="notice-main">
      <div class="notice-top">
        <span class="notice-subject">
          ${esc(n.discipline || (n.course ? 'Дисциплина' : 'Институт'))}
        </span>
        ${date.fresh ? '<span class="notice-fresh">новое</span>' : ''}
        <span class="notice-date">${esc(date.text)}</span>
      </div>
      <div class="notice-title">${esc(n.title)}</div>
      ${n.preview ? `<div class="notice-preview">${esc(n.preview)}</div>` : ''}
      <div class="notice-foot">
        ${n.author ? `${icon('user', 13)}<span>${esc(n.author)}</span>` : ''}
        <span class="notice-open">Читать ${icon('chevronRight', 13)}</span>
      </div>
    </div>
  </button>`;
};

// Что за файл — видно по значку раньше, чем прочитано название: у
// преподавателей они называются «Федотова_ТА_КРиДК_СР1_Деловое письмо».
export function fileLook(name, link) {
  const what = (name + ' ' + (link || '')).toLowerCase();
  if (/\.pdf(\?|$|%|\s)/.test(what)) return { glyph: 'fileText', label: 'PDF' };
  if (/\.docx?(\?|$|%|\s)/.test(what)) return { glyph: 'edit', label: 'DOC' };
  if (/\.xlsx?(\?|$|%|\s)/.test(what)) return { glyph: 'grid', label: 'Таблица' };
  if (/\.pptx?(\?|$|%|\s)/.test(what)) return { glyph: 'palette', label: 'Слайды' };
  if (/\.zip|\.rar|\.7z/.test(what)) return { glyph: 'folder', label: 'Архив' };
  if (/ссылк|http/.test(what)) return { glyph: 'link', label: 'Ссылка' };
  return { glyph: 'clipboard', label: '' };
}

const fileRow = f => {
  const look = fileLook(f.name, f.link);
  return `
  <button class="notice-card file-card" data-link="${esc(f.link)}">
    <div class="notice-badge">${icon(look.glyph, 19)}</div>
    <div class="notice-main">
      <div class="notice-title">${esc(f.name)}</div>
      <div class="notice-foot">
        <span>${esc(f.subject)}</span>
        ${look.label ? `<span class="file-kind">${esc(look.label)}</span>` : ''}
        <span class="notice-open">Открыть ${icon('external', 13)}</span>
      </div>
    </div>
  </button>`;
};

/**
 * Всё, что ОРИОКС знает о заданиях, — одним плоским списком со сроками.
 *
 * Предмет здесь часть строки, а не заголовок блока: задание нельзя
 * понять в отрыве от него, а группировка по дисциплинам давала полсотни
 * строк, в которых не видно главного — что делать в ближайшие дни.
 *
 * Живёт отдельно от экрана, потому что тот же список нужен главной: она
 * показывает из него три ближайших дела.
 */
export function flatten(tasks, sched, start, shift) {
  const all = [];
  (tasks.disciplines || []).forEach(d => (d.events || []).forEach(e => {
    const at = lessonDay(sched, start, e, d.name, shift);
    const due = at ? at.date : dueDate(start, e.week);
    const left = daysLeft(due);
    all.push({
      ...e,
      idx: all.length,
      // Пара, на которой сдают: по ней и показываем день вместо
      // безликого «конца второй недели».
      lesson: at ? at.lesson : null,
      exactDay: !!(at && at.exact),
      subject: d.name,
      title: titleOf(e),
      due,
      left,
      bucket: bucketOf(left),
    });
  }));
  return all;
}

/**
 * Несданные задания, ближайшие сверху.
 *
 * Формальности (посещаемость, «порядок НБС») и события сессии сюда не
 * попадают: сдавать там нечего, а строк они дают больше трети.
 */
export function pendingOf(all) {
  return all.filter(t => t.task && !t.done)
    .sort((a, b) => (a.left ?? 9999) - (b.left ?? 9999));
}

/**
 * Для главной: сперва то, что впереди, и только потом просроченное, от
 * свежего к старому. В pendingOf просроченное стоит первым — на экране
 * со списком это верно, а в трёх строчках главной сентябрьские хвосты
 * вытесняли контрольную, которая завтра.
 */
export function nearestOf(all) {
  const list = pendingOf(all);
  const late = t => t.left !== null && t.left < 0;
  return [...list.filter(t => !late(t)), ...list.filter(late).reverse()];
}

const doneRow = t => `
  <div class="todo done">
    <div class="todo-main">
      <div class="todo-subject">${esc(t.subject)}</div>
      <div class="todo-what">${esc(t.title.main)}</div>
    </div>
    <div class="todo-side">
      <div class="todo-grade">${t.grade} из ${t.max_grade}</div>
    </div>
  </div>`;

// ─────────────── успеваемость ───────────────

/** Балл без лишних нулей: 8, 7,5. */
export const num = x => {
  const n = Number(x) || 0;
  return Number.isInteger(n) ? String(n) : n.toFixed(1).replace('.', ',');
};

/**
 * Где человек сейчас по предмету.
 *
 * У дисциплины ОРИОКС отдаёт `max_grade` — максимум по УЖЕ оценённым
 * точкам («10 из 10» после первой лабораторной), а не за семестр. Семестр
 * — это `semester_max`, сумма максимумов всех точек (сервер считает; для
 * старого ответа досчитываем здесь). Процент «от выставленного» — второе
 * число: 10 из 100 в сентябре не провал, если это 10 из 10 возможных.
 *
 * У зачёта одна граница — «зачтено» с 50; у экзамена и дифзачёта шкала.
 */
export function standing(d) {
  const ev = (d && d.events) || [];
  const sum = (list, f) => list.reduce((n, e) => n + (Number(f(e)) || 0), 0);
  const got = d && d.current_grade != null ? Number(d.current_grade) || 0
    : sum(ev.filter(e => e.done), e => e.grade);
  const max = Number(d && d.semester_max) || sum(ev, e => e.max_grade);
  const gradedMax = sum(ev.filter(e => e.done), e => e.max_grade);
  const pct = gradedMax ? Math.round(got / gradedMax * 100) : null;
  const pass = /^зач[её]т$/i.test(((d && d.control_form) || '').trim());
  const scale = pass ? [{ from: 50, label: 'Зачтено' }]
    : GRADES.filter(g => g.from > 0);
  const now = scale.find(g => got >= g.from) || null;
  const next = scale.slice().reverse().find(g => got < g.from) || null;
  return {
    got, max, gradedMax, pct,
    now: now ? now.label : null,
    next: next ? { label: next.label, left: next.from - got } : null,
    share: max ? Math.min(100, Math.round(got / max * 100)) : 0,
  };
}

/** «Сегодня», «вчера», «3 дня назад» — по времени UTC из базы. */
export function agoLabel(utc, now = new Date()) {
  const t = Date.parse(String(utc || '').replace(' ', 'T') + 'Z');
  if (!t) return '';
  const day = d => Math.floor((d - new Date(d).getTimezoneOffset() * 60000) / 86400000);
  const n = day(now.getTime()) - day(t);
  if (n <= 0) return 'сегодня';
  if (n === 1) return 'вчера';
  const m10 = n % 10, m100 = n % 100;
  const w = m10 === 1 && m100 !== 11 ? 'день'
    : m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14) ? 'дня' : 'дней';
  return `${n} ${w} назад`;
}

/** Недавно выставленные баллы: точки, которые сторож видел меняющимися. */
export function recentGrades(tasks, recent) {
  const out = [];
  ((tasks && tasks.disciplines) || []).forEach((d, di) => (d.events || []).forEach(e => {
    const at = recent && e.key && recent[e.key];
    if (at && e.done) out.push({ ...e, subject: d.name, di, at });
  }));
  return out.sort((a, b) => String(b.at).localeCompare(String(a.at)));
}

const perfRow = (d, i) => {
  const s = standing(d);
  const tail = s.next ? `до «${s.next.label}» ${num(s.next.left)} б.`
    : s.now ? s.now : '';
  return `
    <button class="perf-row" data-disc="${i}">
      <div class="perf-top">
        <div class="perf-name">${esc(d.name)}</div>
        <div class="perf-score"><b>${num(s.got)}</b> из ${num(s.max)}</div>
      </div>
      <div class="perf-bar"><i style="width:${s.share}%"></i></div>
      <div class="perf-sub">
        ${[d.control_form ? esc(d.control_form) : '',
    s.pct === null ? 'оценок пока нет' : `взято ${s.pct}% от выставленного`,
    esc(tail)].filter(Boolean).join(' · ')}
      </div>
    </button>`;
};

const recentRow = r => `
  <div class="todo tap" data-disc="${r.di}">
    <div class="todo-main">
      <div class="todo-subject">${esc(r.subject)}</div>
      <div class="todo-what">${esc(r.name)}</div>
    </div>
    <div class="todo-side">
      <div class="todo-when"><b>${num(r.grade)}</b> из ${num(r.max_grade)}</div>
      <div class="todo-left">${esc(agoLabel(r.at))}</div>
    </div>
  </div>`;

/** Все контрольные точки предмета — то, ради чего открывают ОРИОКС. */
function disciplineSheet(d, recent) {
  const s = standing(d);
  const events = (d.events || []).slice()
    .sort((a, b) => (a.week ?? 99) - (b.week ?? 99));
  sheet({
    title: d.name,
    cancel: 'Закрыть',
    height: '78vh',
    body: `
      <div class="perf-head">
        <div class="perf-big"><b>${num(s.got)}</b> из ${num(s.max)}</div>
        <div class="row-subtitle">
          ${[d.control_form ? esc(d.control_form) : '',
    d.exam_date ? `сдача ${esc(String(d.exam_date))}` : '',
    s.pct === null ? '' : `взято ${s.pct}% от выставленного`]
    .filter(Boolean).join(' · ')}
        </div>
        <div class="perf-bar" style="margin-top:10px"><i style="width:${s.share}%"></i></div>
        ${s.next ? `<div class="row-subtitle" style="margin-top:8px">
          До «${esc(s.next.label)}» не хватает ${num(s.next.left)} б.</div>` : ''}
        ${(d.teachers || []).length ? `<div class="row-subtitle" style="margin-top:8px">
          ${icon('teacher', 14)} ${esc(d.teachers.join(', '))}</div>` : ''}
      </div>
      <div class="list-card" style="margin-top:12px">
        ${events.map(e => {
    const fresh = recent && e.key && recent[e.key];
    return `
          <div class="todo ${e.done ? '' : 'perf-wait'}">
            <div class="todo-main">
              <div class="todo-subject">${esc(e.name)}${fresh
      ? ' <span class="perf-new">новое</span>' : ''}</div>
              <div class="todo-what">${[esc(e.type), e.week ? `${e.week}-я неделя` : '']
      .filter(Boolean).join(' · ')}</div>
            </div>
            <div class="todo-side">
              <div class="todo-when">${e.done ? `<b>${num(e.grade)}</b> из ${num(e.max_grade)}`
      : `— из ${num(e.max_grade)}`}</div>
            </div>
          </div>`;
  }).join('')}
      </div>`,
  });
}

// ─────────────── сдача работ (фундамент, только владелец) ───────────────

/**
 * Сдача работ в ОРИОКС. В ОРИОКС это «обращения»: работа уходит
 * преподавателю, дальше переписка со статусами. Пока без файлов —
 * протокол загрузки ещё не разобран — и открыто только владельцу: сервер
 * отдаёт `homework_beta` лишь ему, маршрут остальным отвечает 404.
 */
async function loadHomework(box) {
  if (!box || box.dataset.loaded) return;
  box.dataset.loaded = '1';
  box.innerHTML = '<div class="skeleton" style="height:120px"></div>';
  let hw;
  try {
    hw = await get('/api/orioks/homework', { timeout: 30000 });
  } catch (err) {
    delete box.dataset.loaded;
    box.innerHTML = `<div class="card" style="padding:16px">
      <div class="row-subtitle">${esc(err.message)}</div></div>`;
    return;
  }
  if (!hw.web) {
    box.innerHTML = `<div class="card" style="padding:16px">
      <div class="row-subtitle">${esc(hw.error || 'Нужен вход на сайт ОРИОКС')}</div></div>`;
    return;
  }
  const threads = hw.threads || [];
  box.innerHTML = `
    <p class="section-note" style="margin-top:0">
      Бета — видно только тебе. Работа уходит преподавателю по-настоящему,
      как с сайта ОРИОКС. Файлы пока не прикладываются.
    </p>
    <button class="btn-primary" id="hw-new">Отправить работу</button>
    <div class="section-head">
      <div class="section-title">Мои обращения</div>
    </div>
    ${threads.length ? `<div class="list-card">${threads.map(t => `
      <div class="todo ${t.href ? 'tap' : ''}" ${t.href ? `data-hw-open="${esc(t.href)}"` : ''}>
        <div class="todo-main">
          <div class="todo-subject">${esc(t.discipline || 'Дисциплина')}</div>
          <div class="todo-what">${esc([t.title, t.event].filter(Boolean).join(' · '))}</div>
        </div>
        <div class="todo-side">
          <div class="todo-when">${esc(t.status || '')}</div>
          <div class="todo-left">${t.new ? `новых: ${t.new}` : esc(t.created || '')}</div>
        </div>
      </div>`).join('')}</div>`
    : emptyState('Обращений пока нет', 'inbox')}`;

  box.querySelector('#hw-new').addEventListener('click', () => homeworkSheet(hw.form, box));
  box.addEventListener('click', e => {
    const row = e.target.closest('[data-hw-open]');
    // Переписку пока открываем в самом ОРИОКС: страницу обращения ещё
    // не видели вживую — у владельца не было ни одного.
    if (row) openLink('https://orioks.miet.ru' + row.dataset.hwOpen);
  });
}

function homeworkSheet(form, box) {
  const discs = (form && form.disciplines) || [];
  const option = (v, t) => `<option value="${esc(String(v))}">${esc(t)}</option>`;
  sheet({
    title: 'Отправить работу',
    height: '82vh',
    body: `
      <div class="field-group">
        <div class="field-label">Дисциплина</div>
        <select class="field-input" id="hw-dis">
          ${discs.map(d => option(d.id, d.name)).join('')}
        </select>
      </div>
      <div class="field-group">
        <div class="field-label">Контрольное мероприятие</div>
        <select class="field-input" id="hw-km"></select>
      </div>
      <div class="field-group">
        <div class="field-label">Тип работы</div>
        <select class="field-input" id="hw-type">
          ${((form && form.types) || []).map(t => option(t.id, t.name)).join('')}
        </select>
      </div>
      <div class="field-group">
        <div class="field-label">Название — можно пусто</div>
        <input class="field-input" id="hw-title" maxlength="200">
      </div>
      <div class="field-group">
        <div class="field-label">Вариант — до пяти символов</div>
        <input class="field-input" id="hw-variant" maxlength="5">
      </div>
      <div class="field-group">
        <div class="field-label">Описание</div>
        <textarea class="field-input" id="hw-msg" rows="5" maxlength="5000"
          placeholder="Что сдаёшь и что важно знать преподавателю"></textarea>
      </div>
      <button class="btn-primary" id="hw-send" style="margin-top:12px">Отправить</button>`,
    onMount(root, close) {
      const dis = root.querySelector('#hw-dis');
      const km = root.querySelector('#hw-km');
      const fillKm = () => {
        const d = discs.find(x => String(x.id) === dis.value);
        km.innerHTML = ((d && d.events) || []).map(e => option(e.id, e.name)).join('');
      };
      dis.addEventListener('change', fillKm);
      fillKm();
      root.querySelector('#hw-send').addEventListener('click', async e => {
        const btn = e.currentTarget;
        const body = {
          dis_id: +dis.value, km_id: +km.value,
          type: +root.querySelector('#hw-type').value,
          title: root.querySelector('#hw-title').value,
          variant: root.querySelector('#hw-variant').value,
          message: root.querySelector('#hw-msg').value,
        };
        if (!body.message.trim()) return toast('Напиши описание');
        if (!await confirmDialog('Отправить работу преподавателю в ОРИОКС? Это по-настоящему.')) return;
        btn.disabled = true;
        try {
          await post('/api/orioks/homework', { ...body, confirm: true }, { timeout: 30000 });
          hapticNotify('success');
          toast('Отправлено в ОРИОКС');
          close();
          delete box.dataset.loaded;
          loadHomework(box);
        } catch (err) {
          toast(err.message);
          btn.disabled = false;
        }
      });
    },
  });
}

export default async function tasksScreen() {
  if (!canTalk) {
    return screen({
      title: 'Учёба',
      body: emptyState('Раздел работает внутри Telegram', 'backpack'),
    });
  }

  let data;
  let news = [];
  // Доступ к сайту ОРИОКС — это не то же самое, что подключение: токен
  // может быть жив, а сессия сайта кончиться. Объявления и подписка на
  // них есть только при живой сессии.
  let web = false;
  try {
    const both = await Promise.all([
      get('/api/orioks', { timeout: 25000 }),
      // Объявления не должны мешать заданиям: не пришли — экран
      // работает дальше, просто без них.
      get('/api/orioks/news', { timeout: 25000 }).catch(() => ({ news: [] })),
    ]);
    data = both[0];
    news = both[1].news || [];
    web = both[1].web === true;
  } catch (err) {
    return screen({
      title: 'Учёба',
      body: `<div class="card" style="padding:18px">
        <div class="row-subtitle">${esc(err.message)}</div></div>`,
    });
  }

  if (!data.linked) return notLinked();
  if (data.error) return linkedButBroken(data.error);

  // Расписание нужно целиком, а не только ради начала семестра: по нему
  // находится день пары, на которой задание и сдают.
  let start = null;
  let sched = null;
  if (settings.group) {
    try {
      sched = await fetchSchedule(settings.group);
      start = semesterStart(sched.semestr);
    } catch { /* без дат покажем недели */ }
  }

  const all = flatten(data.tasks, sched, start, settings.weekShift);

  // ОРИОКС отдаёт вперемешку с заданиями формальности: посещаемость,
  // «порядок НБС», семестровый план. Сдавать там нечего, а строк они
  // дают больше трети — из-за них список и был нечитаемым.
  const tasks = all.filter(t => t.task);
  const session = all.filter(t => t.session)
    .sort((a, b) => (a.left ?? 9999) - (b.left ?? 9999));
  const formal = all.filter(t => !t.task && !t.session);

  const pending = pendingOf(all);
  const done = tasks.filter(t => t.done);

  const soon = pending.filter(t => t.left !== null && t.left <= 7).length;

  // Вложения со всех мероприятий разом, включая те, что висят не на
  // заданиях: у живого студента половина файлов лежит именно там.
  const files = [];
  all.forEach(t => (t.materials || []).forEach(
    m => files.push({ ...m, subject: t.subject, event: t.title.main })));

  const recent = data.recent || {};
  const fresh = recentGrades(data.tasks, recent);
  // Какая вкладка была открыта — удобство, а не данные: пропала память —
  // откроются «Дела».
  let tab = 'todo';
  try { tab = localStorage.getItem('miet-tasks-tab') || 'todo'; } catch { /* нет памяти */ }
  const hwBeta = data.homework_beta === true;
  if (tab !== 'perf' && !(tab === 'hw' && hwBeta)) tab = 'todo';

  const node = screen({
    title: 'Учёба',
    subtitle: start ? 'Дела, баллы и файлы из ОРИОКС'
      : 'Выбери группу в профиле, чтобы видеть даты',
    actions: `<button class="icon-btn" data-action="orioks">${icon('external', 19)}</button>`,
    body: `
      <div class="pill-row" id="tabs" style="margin-bottom:14px">
        <button class="pill ${tab === 'todo' ? 'active' : ''}" data-tab="todo">Дела</button>
        <button class="pill ${tab === 'perf' ? 'active' : ''}" data-tab="perf">
          Успеваемость${fresh.length ? ` · ${fresh.length} нов.` : ''}
        </button>
        ${hwBeta ? `<button class="pill ${tab === 'hw' ? 'active' : ''}" data-tab="hw">
          Сдача</button>` : ''}
      </div>

      <div id="tab-todo" ${tab === 'todo' ? '' : 'hidden'}>
      ${fresh.length ? `
        <button class="list-card perf-hint" data-tab="perf">
          <div class="list-row">
            <div class="list-row-body">
              <div class="row-title">${icon('star', 16)} Новые баллы: ${fresh.length}</div>
              <div class="row-subtitle">${esc(fresh[0].subject)} — ${esc(fresh[0].name)}:
                ${num(fresh[0].grade)} из ${num(fresh[0].max_grade)}</div>
            </div>
          </div>
        </button>` : ''}
      <div class="kpi-grid">
        <div class="kpi-tile">
          <div class="kpi-number">${pending.length}</div>
          <div class="kpi-label">Не сдано</div>
        </div>
        <div class="kpi-tile">
          <div class="kpi-number">${soon}</div>
          <div class="kpi-label">На этой неделе</div>
        </div>
      </div>

      ${news.length ? `
        <div class="section-head">
          <div class="section-title with-icon">
            ${icon('megaphone', 17)} Что задали
          </div>
          ${news.length > 3 ? `<button class="section-link"
            id="toggle-news">${news.length}</button>` : ''}
        </div>
        <p class="section-note">
          Объявления преподавателей — то, что они пишут к занятию.
        </p>
        <div class="notice-list">
          ${news.slice(0, 3).map(newsRow).join('')}
        </div>
        <div class="notice-list" id="news-rest" hidden>
          ${news.slice(3).map(newsRow).join('')}
        </div>` : ''}


      <div class="pill-row" id="kinds" style="margin:14px 0 4px">
        ${KINDS.map(k => `
          <button class="pill ${k.id === 'all' ? 'active' : ''}"
                  data-kind="${k.id}">${esc(k.label)}</button>`).join('')}
      </div>

      <div id="task-list"></div>

      ${session.length ? `
        <div class="section-head"><div class="section-title with-icon">${icon('award', 17)} Сессия</div></div>
        <p class="section-note">Экзамены и зачёты — ими семестр кончается.</p>
        <div class="list-card">${session.map(taskRow).join('')}</div>` : ''}

      ${done.length ? `
        <div class="section-head">
          <div class="section-title">Сдано</div>
          <button class="section-link" id="toggle-done">${done.length}</button>
        </div>
        <div class="list-card" id="done-list" hidden>
          ${done.map(doneRow).join('')}
        </div>` : ''}

      ${files.length ? `
        <div class="section-head">
          <div class="section-title with-icon">${icon('folder', 17)} Файлы от преподавателей</div>
          <button class="section-link" id="toggle-files">${files.length}</button>
        </div>
        <p class="section-note">
          Методички, условия и бланки. Это всё, что ОРИОКС знает о
          заданиях сверх их названий.
        </p>
        <div class="notice-list" id="files-list" hidden>
          ${files.map(fileRow).join('')}
        </div>` : ''}

      ${formal.length ? `
        <div class="section-head">
          <div class="section-title">Не задания</div>
          <button class="section-link" id="toggle-formal">${formal.length}</button>
        </div>
        <p class="section-note">
          Посещаемость, активность и записи для порядка — сдавать нечего.
        </p>
        <div class="list-card" id="formal-list" hidden>
          ${formal.map(t => `
            <div class="todo done">
              <div class="todo-main">
                <div class="todo-subject">${esc(t.subject)}</div>
                <div class="todo-what">${esc(t.title.main)}</div>
              </div>
              <div class="todo-side">
                <div class="todo-left">${t.max_grade ? `до ${t.max_grade} б.` : '—'}</div>
              </div>
            </div>`).join('')}
        </div>` : ''}

      </div>

      <div id="tab-perf" ${tab === 'perf' ? '' : 'hidden'}>
        ${fresh.length ? `
          <div class="section-head" style="margin-top:0">
            <div class="section-title with-icon">${icon('star', 17)} Новые баллы</div>
          </div>
          <p class="section-note">Выставленное за последние две недели.</p>
          <div class="list-card">${fresh.slice(0, 8).map(recentRow).join('')}</div>` : ''}

        <div class="section-head" ${fresh.length ? '' : 'style="margin-top:0"'}>
          <div class="section-title with-icon">${icon('chart', 17)} По предметам</div>
        </div>
        <p class="section-note">
          Сумма баллов за семестр из ОРИОКС. Нажми на предмет — покажу все
          контрольные точки.
        </p>
        <div class="list-card">
          ${data.tasks.disciplines.map(perfRow).join('')}
        </div>
      </div>

      ${hwBeta ? `<div id="tab-hw" ${tab === 'hw' ? '' : 'hidden'}></div>` : ''}

      <div class="list-card watch-card" style="margin-top:16px">
        <div class="list-row">
          <div class="list-row-body">
            <div class="row-title">Сообщать о новом</div>
            <div class="row-subtitle">
              Бот напишет в личку, когда поставят баллы${web
    ? ' или преподаватель выложит объявление' : ''}.
              Баллы проверяет раз в полчаса, объявления — раз в полтора, днём.
            </div>
          </div>
          ${toggle(data.notify !== false, 'watch')}
        </div>
      </div>

      <button class="btn-secondary danger-btn" id="unlink" style="margin-top:14px">
        Отключить ОРИОКС
      </button>
      <div class="fab-note">
        Текста задания в ОРИОКС нет вовсе — ни в приложении, ни на сайте.
        Есть файлы, которые выложил преподаватель: они собраны здесь и
        открываются в ОРИОКС.
      </div>`,
  });

  // Список перерисовывается на месте: фильтр по виду работы не должен
  // перезагружать экран и терять прокрутку.
  const listBox = node.querySelector('#task-list');
  let kind = KINDS[0];
  const unfolded = new Set();

  const drawList = () => {
    const items = pending.filter(t => kind.match(`${t.type} ${t.name}`));
    const groups = BUCKETS
      .map(b => ({ ...b, items: items.filter(t => t.bucket === b.id) }))
      .filter(b => b.items.length);

    if (!groups.length) {
      listBox.innerHTML = emptyState(
        kind.id === 'all' ? 'Всё сдано — свободен' : 'Таких работ нет', 'check');
      return;
    }
    listBox.innerHTML = groups.map(g => {
      // «Потом» у студента — полсотни записей: развёрнутым этот блок и
      // превращал экран в простыню. Сворачиваем, оставляя счётчик.
      const folded = g.id === 'later' && g.items.length > 6
        && !unfolded.has(g.id);
      return `
        <div class="section-head">
          <div class="section-title">${esc(g.title)}</div>
          ${folded ? `<button class="section-link" data-unfold="${g.id}">
            ${g.items.length}</button>` : ''}
        </div>
        ${g.note ? `<p class="section-note">${esc(g.note)}</p>` : ''}
        <div class="list-card">
          ${(folded ? g.items.slice(0, 3) : g.items).map(taskRow).join('')}
        </div>`;
    }).join('');
  };
  drawList();

  node.querySelector('#kinds').addEventListener('click', e => {
    const b = e.target.closest('[data-kind]');
    if (!b) return;
    kind = KINDS.find(k => k.id === b.dataset.kind);
    node.querySelectorAll('#kinds .pill').forEach(p => p.classList.remove('active'));
    b.classList.add('active');
    drawList();
  });

  listBox.addEventListener('click', e => {
    const filesBtn = e.target.closest('[data-files]');
    if (filesBtn) return filesSheet(all[+filesBtn.dataset.files]);
    const more = e.target.closest('[data-unfold]');
    if (!more) return;
    // Перерисовываем список целиком вместо поиска соседних узлов: так
    // разметка может меняться, не ломая обработчик.
    unfolded.add(more.dataset.unfold);
    drawList();
  });

  const toggler = (btnId, listId, count) =>
    node.querySelector(btnId)?.addEventListener('click', e => {
      const list = node.querySelector(listId);
      list.hidden = !list.hidden;
      e.target.textContent = list.hidden ? count : 'скрыть';
    });
  toggler('#toggle-done', '#done-list', done.length);
  toggler('#toggle-files', '#files-list', files.length);
  toggler('#toggle-news', '#news-rest', news.length);
  node.addEventListener('click', e => {
    const row = e.target.closest('[data-news]');
    if (row) newsSheet(row.dataset.news, news);
  });
  node.querySelector('#files-list')?.addEventListener('click', e => {
    const row = e.target.closest('[data-link]');
    if (row) openLink(row.dataset.link);
  });
  toggler('#toggle-formal', '#formal-list', formal.length);

  const showTab = id => {
    tab = id;
    try { localStorage.setItem('miet-tasks-tab', id); } catch { /* нет памяти */ }
    node.querySelectorAll('#tabs .pill').forEach(
      p => p.classList.toggle('active', p.dataset.tab === id));
    node.querySelector('#tab-todo').hidden = id !== 'todo';
    node.querySelector('#tab-perf').hidden = id !== 'perf';
    const hw = node.querySelector('#tab-hw');
    if (hw) {
      hw.hidden = id !== 'hw';
      if (id === 'hw') loadHomework(hw);
    }
  };
  if (tab === 'hw') loadHomework(node.querySelector('#tab-hw'));
  node.addEventListener('click', e => {
    const t = e.target.closest('[data-tab]');
    if (t) { haptic('light'); return showTab(t.dataset.tab); }
    const d = e.target.closest('[data-disc]');
    if (d) disciplineSheet(data.tasks.disciplines[+d.dataset.disc], recent);
  });
  node.querySelector('[data-toggle="watch"]')?.addEventListener('click', async e => {
    const t = e.currentTarget;
    const on = !t.classList.contains('on');
    // Переключаем сразу, а откатываем при отказе: подписка — мелочь, и
    // ждать ответа сервера, глядя на неподвижный тумблер, незачем.
    t.classList.toggle('on', on);
    haptic('light');
    try {
      await post('/api/orioks/notify', { on });
      data.notify = on;
    } catch (err) {
      toast(err.message);
      t.classList.toggle('on', !on);
    }
  });
  node.querySelector('[data-action="orioks"]').addEventListener('click',
    () => openLink('https://orioks.miet.ru/main/login'));
  node.querySelector('#unlink').addEventListener('click', async () => {
    if (!await confirmDialog('Отключить ОРИОКС? Токен будет отозван.')) return;
    try {
      await post('/api/orioks/unlink', {});
      account.orioks = false;
      hapticNotify('success');
      refresh();
    } catch (err) { toast(err.message); }
  });

  return node;
}

// ─────────────── подключение ───────────────

function notLinked() {
  const node = screen({
    title: 'Учёба',
    subtitle: 'Что задали, что сдать и файлы из ОРИОКС',
    body: `
      <div class="card" style="padding:18px">
        <div class="row-title" style="margin-bottom:8px">Подключи ОРИОКС</div>
        <div class="row-subtitle" style="line-height:1.55">
          Приложение соберёт все контрольные мероприятия семестра в один
          список: что сдавать, к какому числу и сколько это даёт баллов.
          Ближайшее — сверху, просроченное — отдельно.
        </div>
      </div>

      <div class="warn-note" style="margin-top:12px">
        ${icon('shield', 16)}
        Пароль не сохраняется. ОРИОКС меняет его на токен — в базе лежит
        только токен, и отозвать его можно кнопкой «Отключить».
      </div>

      <button class="btn-primary" id="link" style="margin-top:14px">
        Подключить
      </button>`,
  });

  node.querySelector('#link').addEventListener('click', linkSheet);
  return node;
}

function linkedButBroken(message) {
  const node = screen({
    title: 'Учёба',
    body: `
      <div class="card" style="padding:18px">
        <div class="row-title" style="margin-bottom:6px">ОРИОКС не ответил</div>
        <div class="row-subtitle" style="margin-bottom:14px">${esc(message)}</div>
        <button class="btn-primary" id="relink">Подключить заново</button>
      </div>`,
  });
  node.querySelector('#relink').addEventListener('click', linkSheet);
  return node;
}

function linkSheet() {
  sheet({
    title: 'Вход в ОРИОКС',
    body: `
      <div class="field-group">
        <div class="field-label">Логин</div>
        <input class="field-input" id="olog" autocomplete="username"
               autocapitalize="none" spellcheck="false"
               placeholder="тот же, что при входе в ОРИОКС">
      </div>
      <div class="field-group">
        <div class="field-label">Пароль</div>
        <input class="field-input" id="opass" type="password"
               autocomplete="current-password">
      </div>
      <div class="warn-note">
        ${icon('shield', 16)}
        Пароль уходит в ОРИОКС за доступом к твоему кабинету и нигде не
        сохраняется — ни в боте, ни в телефоне. Доступ нужен, чтобы
        показать текст заданий: в кратком виде ОРИОКС отдаёт только их
        названия. Отключишь — доступ стирается сразу.
      </div>
      <button class="btn-primary" id="ogo" style="margin-top:12px">Войти</button>`,
    onMount(root, close) {
      const go = root.querySelector('#ogo');
      go.addEventListener('click', async () => {
        const login = root.querySelector('#olog').value.trim();
        const password = root.querySelector('#opass').value;
        if (!login || !password) return toast('Введи логин и пароль');
        go.disabled = true;
        go.textContent = 'Подключаю…';
        try {
          await post('/api/orioks/link', { login, password }, { timeout: 45000 });
          account.orioks = true;
          hapticNotify('success');
          close();
          refresh();
        } catch (err) {
          toast(err.message);
          go.disabled = false;
          go.textContent = 'Войти';
        }
      });
    },
  });
}


/**
 * Файлы одного задания.
 *
 * Открываются в ОРИОКС, а не скачиваются сюда: ссылка живёт под
 * сессией института, и подменять её собственным хранилищем значило бы
 * копировать чужие материалы неизвестно куда.
 */
function filesSheet(task) {
  const items = task.materials || [];
  sheet({
    title: task.title.main,
    body: `
      <div class="notice-head tone-${subjectLook(task.subject).tone}">
        <div class="notice-badge">
          ${subjectArt(subjectLook(task.subject).glyph, 22)}
        </div>
        <div class="notice-head-text">
          <div class="notice-subject">${esc(task.subject)}</div>
          <div class="notice-head-meta">
            ${icon('clipboard', 13)}
            <span>${esc(task.title.main)}</span>
          </div>
        </div>
      </div>
      <div class="notice-list">
        ${items.map((m, i) => {
          const look = fileLook(m.name, m.link);
          return `
          <button class="notice-card file-card" data-open="${i}">
            <div class="notice-badge">${icon(look.glyph, 19)}</div>
            <div class="notice-main">
              <div class="notice-title">${esc(m.name)}</div>
              <div class="notice-foot">
                ${m.kind ? `<span>${esc(m.kind)}</span>` : ''}
                ${look.label
                  ? `<span class="file-kind">${esc(look.label)}</span>` : ''}
                <span class="notice-open">Открыть ${icon('external', 13)}</span>
              </div>
            </div>
          </button>`;
        }).join('')}
      </div>
      <div class="fab-note">
        Откроется в ОРИОКС. Если попросит войти — это обычный вход,
        приложение тут ни при чём.
      </div>`,
    onMount(root) {
      root.addEventListener('click', e => {
        const row = e.target.closest('[data-open]');
        if (row) openLink(items[+row.dataset.open].link);
      });
    },
  });
}


/**
 * Объявление преподавателя целиком.
 *
 * Текст тянется отдельным запросом, а не вместе со списком: объявлений
 * бывает два десятка, а читают обычно одно, и качать все ради этого —
 * лишние секунды на каждом открытии экрана.
 */
async function newsSheet(href, list) {
  const known = (list || []).find(n => n.href === href) || {};
  const look = subjectLook(known.discipline);
  const date = newsDate(known.date);

  sheet({
    title: known.title || 'Объявление',
    body: `
      <div class="notice-head tone-${look.tone}">
        <div class="notice-badge">${subjectArt(look.glyph, 22)}</div>
        <div class="notice-head-text">
          <div class="notice-subject">
            ${esc(known.discipline || 'Объявление')}
          </div>
          <div class="notice-head-meta">
            ${known.author ? `${icon('user', 13)}
              <span>${esc(known.author)}</span>` : ''}
            ${date.text ? `${icon('clock', 13)}
              <span>${esc(date.text)}</span>` : ''}
          </div>
        </div>
      </div>
      <div class="notice-body" id="notice-body">
        <div class="skeleton notice-skeleton"></div>
        <div class="skeleton notice-skeleton"></div>
        <div class="skeleton notice-skeleton short"></div>
      </div>`,
    onMount(root) {
      const box = root.querySelector('#notice-body');
      post('/api/orioks/news', { item: href }, { timeout: 25000 })
        .then(r => {
          const it = r.item || {};
          if (!it.text) {
            box.innerHTML = emptyState(
              r.error || 'ОРИОКС не отдал текст объявления', 'info');
            return;
          }
          box.innerHTML = it.text.split('\n').filter(Boolean)
            .map(line => NUMBERED.test(line)
              ? `<p class="notice-item">${linkify(line)}</p>`
              : `<p>${linkify(line)}</p>`).join('');
        })
        .catch(err => { box.innerHTML = emptyState(err.message, 'info'); });

      box.addEventListener('click', e => {
        const a = e.target.closest('a[data-url]');
        if (!a) return;
        e.preventDefault();
        openLink(a.dataset.url);
      });
    },
  });
}



/**
 * Текст со ссылками: преподаватели дают в объявлениях литературу
 * ссылками, и оставлять их непрожимаемой строкой — значит заставлять
 * переписывать адрес руками.
 *
 * Экранируем по кускам, а не целиком: экранированный текст уже нельзя
 * разбирать регулярным выражением, не рискуя склеить разметку.
 */
export function linkify(text) {
  const parts = String(text).split(/(https?:\/\/[^\s<>"']+)/g);
  return parts.map((part, i) => {
    if (i % 2 === 0) return esc(part);
    const shown = part.length > 48 ? part.slice(0, 45) + '…' : part;
    return `<a href="#" data-url="${esc(part)}">${esc(shown)}</a>`;
  }).join('');
}


// Строка списка внутри объявления: «1.», «2)», «А)», «·». Преподаватели
// пишут задания перечнем, и сплошным текстом он читается вдвое хуже.
export const NUMBERED = /^\s*(?:[0-9]{1,2}\s*[.)]|[А-Яа-яA-Za-z]\s*\)|[·•\-–])\s+/;
