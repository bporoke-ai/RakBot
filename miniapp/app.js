'use strict';

const $ = selector => document.querySelector(selector);
const app = window.Telegram?.WebApp;
const initData = app?.initData || '';
// No Telegram launch data means the local preview is fully isolated from the API.
const demo = !initData && !location.hash.includes('tgWebAppData=');
const panel = $('#main');
const sheet = $('#sheet');
const modes = {slava: 'Дядя Слава', slava3: 'Дядя Слава 3', existing: 'Свой аккаунт', auto: 'Авто'};
const modesInfo = {
  slava: 'Подобрать сервер, ник и пароль. После выхода нового персонажа бот пришлёт account.json с паролем в личный чат владельца.',
  slava3: 'Бот случайно выберет до 10 серверов и запустит на каждый по 5 ботов (всего 50), каждому сгенерирует свободный ник и пароль из 6 цифр. Каждый новый персонаж проходит полный сюжет. При занятом нике ник заменится, при очереди на сервере бот перейдёт на другой сервер пула. Пауза между запусками — 10 секунд.',
  existing: 'Войти за готового персонажа на сервере.',
  auto: 'Создать персонажей со случайными никами.',
};
const icons = {
  bots: 'M12 7V3H9 M6 7h12a3 3 0 0 1 3 3v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-8a3 3 0 0 1 3-3Z M1 12v4m22-4v4M8 12v3m8-3v3',
  log: 'M5 3h12a2 2 0 0 1 2 2v16H6a3 3 0 0 1-3-3V5a2 2 0 0 1 2-2ZM19 16H6a3 3 0 0 0-3 3M7 8h8M7 12h5',
  settings: 'm9 4 1-2h4l1 2 2 1 2.5-.2 2 3.5L20 11v2l1.5 2.7-2 3.5L17 19l-2 1-1 2h-4l-1-2-2-1-2.5.2-2-3.5L4 13v-2L2.5 8.3l2-3.5L7 5ZM15.5 12a3.5 3.5 0 1 0-7 0 3.5 3.5 0 0 0 7 0Z',
  refresh: 'M20 5v5h-5M4 19v-5h5M4 9a8.4 8.4 0 0 1 15-2l1 3M4 14l1 3a8.4 8.4 0 0 0 15-2',
  right: 'm9 6 6 6-6 6', down: 'm6 9 6 6 6-6', close: 'M6 6l12 12M6 18 18 6',
  plus: 'M5 12h14M12 5v14', minus: 'M5 12h14',
  chip: 'M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3M19 9h3m-3 6h3',
  clock: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 7v5l3 2',
  queue: 'M8 6h13M8 12h10M8 18h6M3 6h.1M3 12h.1M3 18h.1',
  wifi: 'M2 8a15 15 0 0 1 20 0M5.5 12a10 10 0 0 1 13 0M9 16a5 5 0 0 1 6 0M12 20h.01',
  play: 'M7 4v16l13-8Z', stop: 'M6 6h12v12H6z',
  route: 'M5 8a3 3 0 1 1 0-6 3 3 0 0 1 0 6ZM19 22a3 3 0 1 1 0-6 3 3 0 0 1 0 6ZM8 5h9a3.5 3.5 0 0 1 0 7H7a3.5 3.5 0 0 0 0 7h9',
  slava: 'M5 21V4m0 1c5-5 9 4 15-1v10c-6 5-10-4-15 1',
  slava3: 'M4 6h16M4 12h10M4 18h16M18 9v6',
  existing: 'M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM4 21v-2a6 6 0 0 1 6-6h4a6 6 0 0 1 6 6v2',
  auto: 'm14 2-11 12h8l-1 8 11-13h-8Z',
  heart: 'M12 21 3 12C-2 4 8 1 12 7c4-6 14-3 9 5z',
  wallet: 'M20 9V7H5a2 2 0 0 1-.5-4L17 2v5M3 5v14a2 2 0 0 0 2 2h15v-5m1-5h-5a2.5 2.5 0 0 0 0 5h5z',
  proxy: 'M12 2 4 5v6c0 5 4 9 8 11 4-2 8-6 8-11V5zM9 12l2 2 4-4',
  server: 'M3 4h18v6H3zM3 14h18v6H3zM7 7h.1M7 17h.1',
  alert: 'M12 8v5m0 4h.1M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0Z',
};
function icon(kind, size = 20) {
  const fill = ['play','stop'].includes(kind) ? 'currentColor' : 'none';
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="${fill}" stroke="currentColor"
      stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${icons[kind]}"/></svg>`;
}
const esc = value => String(value ?? '').replace(/[&<>"']/g, k => ({
  '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
})[k]);
const fmt = n => Number(n).toLocaleString('ru-RU', {maximumFractionDigits: 1});
const available = (n, suffix = '') => n == null ? '—' : fmt(n) + suffix;
const pct = (n, total) => total > 0 ? Math.max(0, Math.min(100, Math.round(100 * n / total))) : 0;
const progress = (n, total) => `<span class="meter"><i style="width:${pct(n, total)}%"></i></span>`;

// Original pixel portraits. Each worker keeps its own colour and silhouette across views.
function avatar(id) {
  const i = (id - 1) % 5;
  const [bg, color, light, shade] = [
    ['#372859','#9166fb','#d5b9ff','#6239b0'], ['#173d43','#29bfad','#84fce4','#137b85'],
    ['#492c2a','#fb8954','#ffe198','#bd5037'], ['#21385e','#518cf7','#9edefe','#3251b3'],
    ['#492740','#ea609d','#ffc7e2','#9e366d'],
  ][i];
  const hats = [
    'M5 6V4h2V3h6v1h2v2zM3 7V6h14v1z',
    'M4 8V5h2V3h2v2h4V3h2v2h2v3z',
    'M4 7V5h2V4h8v1h2v2zM3 7h14v1H3zM9 3h2v3H9z',
    'M3 12V6h2V4h2V3h6v1h2v2h2v6h-2V7H5v5z',
    'M4 8V3h2v1h2v2h4V4h2V3h2v5z',
  ];
  return `<span class="avatar" style="background:${bg}"><svg viewBox="0 0 20 20" shape-rendering="crispEdges" aria-hidden="true">
    <path fill="${shade}" d="M5 7h10v1h2v6h-2v2h-2v1h3v1h2v2H2v-2h2v-1h3v-1H5v-2H3V8h2z"/>
    <path fill="${color}" d="M5 6h10v2h1v6h-2v1H6v-1H4V8h1zM4 17h3v3H4zm9 0h3v3h-3z"/>
    <path fill="#16132b" d="M6 8h8v1h1v4h-1v1H6v-1H5V9h1zM7 17h6v3H7z"/>
    <path fill="${light}" d="M7 10h2v2H7zm4 0h2v2h-2zM9 17h2v1H9zM3 9h1v3H3z"/>
    <path fill="${color}" d="${hats[i]}"/><path fill="${light}" d="M6 5h3v1H6zM5 7h2v1H5z"/>
    <path fill="${shade}" d="M13 6h2v2h-2zM5 14h2v1H5z"/>
    </svg></span>`;
}

function demoState() {
  const endpoint = '192.0.2.45:7777';
  const names = ['Alex_Volkov', 'Mark_Torres', 'Ivan_Sokolov', 'Niko_Laurent', 'Max_Morozov'];
  const tasks = ['Отправиться к шахте', 'Купить аптечку', 'Доехать до АЗС', '', ''];
  const bots = names.map((nick, i) => ({
    id: i + 1, nick, alive: i !== 4, online: i < 3, mode: 'slava', endpoint, proxy: false,
    label: i < 3 ? 'В игре' : i === 3 ? 'Подключение' : 'Остановлен',
    task: tasks[i], stage: [20, 7, 11][i], total: 28,
    action: ['Едет по маршруту', 'Ожидает меню магазина', 'Едет по маршруту'][i],
    health: [92, 83, 96][i], money: [12350, 7500, 11200][i], ram: [45, 51, 42, 37][i],
    position: i < 3 ? [2754 - i * 120, -1204 - i * 332, 33] : null,
    remaining: [1350, null, 670][i],
    events: i < 3 ? ['Вход подтверждён', 'Получены координаты', tasks[i]] :
      [i === 3 ? 'Подключение к серверу' : 'Процесс остановлен'],
  }));
  return {
    batch: 'preview', bots, total: 5, queued: 0, failed: 0, endpoint, note: '', starting: false,
    memory: {used: 214, limit: 512, reserve: 102, slots: 3},
    limits: {slava: 5, existing: 1, auto: 5}, settings: {tutorial: true, proxyReady: true, proxy: false}
  };
}

let state = demo ? demoState() : null;
let page = 'bots', filter = 'all', sheetView = '', selected = null, sheetBatch = null;
let pending = false, loading = false, offline = false, expired = false;
let toastTimer, revision = 0;
const pages = {bots: 'Боты', log: 'Журнал', settings: 'Настройки'};
const live = () => state.starting || state.bots.some(b => b.alive);
const status = b => !b.alive ? 'off' : b.online ? 'online' : 'waiting';
const badge = b => `<span class="badge ${status(b)}"><i></i>${!b.alive ? 'Офлайн' : b.online ? 'В игре' : 'Вход'}</span>`;
const textTask = b => !b.alive ? b.problem || b.label :
  b.problem || (b.completed ? 'Обучение пройдено' : b.task || b.action || (b.online ? modes[b.mode] : b.label));
const hasProgress = b => b.total > 0 && b.stage != null;
function card(b) {
  return `<button class="bot box" data-bot="${b.id}">
    ${avatar(b.id)}
    <span class="bot-copy">
      <span class="bot-top"><b>${esc(b.nick)}</b>${badge(b)}</span>
      ${state.paired || state.multiServer ? `<small>${esc(b.endpoint)}</small>` : ''}
      <span class="task ${b.problem ? 'warn' : ''}">${esc(textTask(b))}</span>
      ${hasProgress(b) && b.alive ? `<span class="track">${progress(b.stage, b.total)}<small>${b.stage} / ${b.total}</small></span>` : ''}
    </span>${icon('right', 17)}</button>`;
}

function overview() {
  const {bots, memory, total, starting, queued, failed, note} = state;
  const online = bots.filter(b => b.online).length;
  const active = bots.filter(b => b.alive).length;
  const ram = memory ? pct(memory.used, memory.limit) : null;
  const header = `<section class="summary">
    <div class="hero">
      <div class="hero-title"><i class="dot ${online ? 'active' : ''}"></i>Боты в игре</div>
      <div class="score">${online}${total ? `<span>/ ${total}</span>` : ''}</div>
      ${live() ? `<button class="btn glass" data-action="stop-all">${icon('stop', 17)}Остановить всех</button>` :
        `<button class="btn primary" data-launch="slava">${icon('play', 16)}Запустить</button>`}
    </div>
    <button class="resources box" data-action="resources">
      <span class="resource-heading">Сводка ${icon('right',18)}</span>
      <span class="stat">${icon('wifi')}<span>Вход</span><strong>${active - online}</strong></span>
      <span class="stat">${icon('queue')}<span>Очередь</span><strong>${queued}</strong></span>
      <span class="stat">${icon('chip')}<span>RAM</span><strong>${ram == null ? '—' : ram + '%'}</strong></span>
      ${memory ? progress(memory.used, memory.limit) : ''}
    </button>
  </section>`;
  const message = starting || /ошибк|остановлена:|недостаточно|повторите запуск/i.test(note) ? note : '';
  const notice = message || failed ? `<div class="note">${icon(starting ? 'clock' : 'alert',18)}
      <span>${esc(message)}${failed ? ` Не удалось запустить ботов: ${failed}.` : ''}</span></div>` : '';
  if (!bots.length && !live()) {
    return header + notice + `<h2>Режимы запуска</h2><section class="grid modes">${Object.entries(modes).map(([key, title]) =>
      `<button class="box option" data-launch="${key}"><span class="art ${key}">${icon(key,24)}</span>
      <span><b>${title}</b><small>${modesInfo[key]}</small></span>${icon('right',18)}</button>`).join('')}</section>`;
  }
  const visible = bots.filter(b => filter === 'all' || status(b) === filter);
  const filters = {all:'Все статусы', online:'В игре', waiting:'Вход', off:'Офлайн'};
  return header + notice + `<div class="section-head"><h2>Мои боты <small>${bots.length}</small></h2>
      <label class="picker">${filters[filter]}${icon('down',16)}
        <select id="filter" aria-label="Фильтр по статусу">${Object.entries(filters).map(([key,label]) =>
          `<option value="${key}" ${key === filter ? 'selected' : ''}>${label}</option>`).join('')}</select>
      </label></div>
    <section class="grid">${visible.map(card).join('') || `<div class="empty box">${!bots.length && starting ?
        'Ожидаем подключения первого бота…' : 'Нет ботов с таким статусом.'}</div>`}</section>`;
}

function events(b) {
  const list = [...b.events].reverse();
  return list.length ? `<ol class="events">${list.map(item => `<li>${esc(item)}</li>`).join('')}</ol>`
    : '<p class="muted">У этого бота пока нет событий.</p>';
}
function journal() {
  return `<h1>Журнал</h1>
    ${state.note ? `<div class="note">${icon('queue')} ${esc(state.note)}</div>` : ''}
    <div class="grid logs">${state.bots.map(b => `<article class="box">
      <button class="log-head" data-bot="${b.id}">${avatar(b.id)}<b>${esc(b.nick)}</b>${icon('right',16)}</button>
      ${events(b)}</article>`).join('') || '<div class="empty box">Здесь появятся события после запуска ботов.</div>'}</div>`;
}

function row(title, value) {
  return `<div class="row"><span>${title}</span><b>${esc(value)}</b></div>`;
}
function resources() {
  const {memory, bots, queued, endpoint} = state;
  return `<div class="box info">
    ${state.paired ? row('План запуска', '10 серверов по 2 бота') :
      state.multiServer ? row('План запуска', 'По 5 ботов на 10 случайных серверах (50)') : row('Сервер', endpoint || 'Не выбран')}
    ${row('Запущено', bots.filter(b => b.alive).length)}
    ${row('В очереди', queued)}
    ${row('В игре', bots.filter(b => b.online).length)}
    ${row('Остановлено', bots.filter(b => !b.alive).length)}
  </div>
  <h3>Память хостинга</h3>
  ${memory ? `<div class="box info">
      ${row('Занято', fmt(memory.used) + ' / ' + fmt(memory.limit) + ' МиБ')}
      ${progress(memory.used, memory.limit)}
      ${row('Резерв', fmt(memory.reserve) + ' МиБ')}
      ${row('Место по RAM', '≈ ' + memory.slots + ' ботов')}
    </div><p class="muted">Это оценка по памяти. Лимит запуска задаётся отдельно.</p>`
  : '<p class="muted">Хостинг не передал лимит памяти. Память каждого процесса доступна в карточке бота, если её удалось измерить.</p>'}`;
}

function settingsPage() {
  const {settings, limits} = state;
  function toggle(key, kind, title, caption) {
    return `<button role="switch" aria-checked="${settings[key]}" data-setting="${key}" class="option">
      <span class="art">${icon(kind,22)}</span><span><b>${title}</b><small>${caption}</small></span><i class="switch"></i></button>`;
  }
  return `<h1>Настройки</h1><div class="settings-grid"><div>
    <div class="box switches">
      ${toggle('tutorial', 'slava', 'Сюжет в режиме «Авто»', settings.tutorial ? 'Боты проходят обучение' : 'Боты пропускают обучение')}
      ${toggle('proxy', 'proxy', 'Прокси SOCKS5', settings.proxyReady ? 'Адрес сохранён на хостинге' : 'Укажите адрес в чате с ботом')}
    </div>
    <p class="muted">Изменения вступят в силу при следующем запуске.</p>
    <h3>Лимиты запуска</h3><div class="box info">
      ${Object.entries(modes).filter(([k]) => limits[k] != null).map(([k, title]) => row(title, limits[k])).join('')}
    </div></div><div>${resources()}</div></div>`;
}

function render() {
  if (!state) return;
  const focused = document.activeElement;
  const focusKey = focused?.id === 'filter' ? '#filter' : ['bot','setting'].map(k =>
    focused?.dataset[k] ? `[data-${k}="${focused.dataset[k]}"]` : '').find(Boolean);
  const position = panel.scrollTop;
  panel.innerHTML = page === 'bots' ? overview() : page === 'log' ? journal() : settingsPage();
  panel.scrollTop = position;
  if (focusKey && !sheet.open) $(focusKey)?.focus({preventScroll: true});
  document.querySelectorAll('nav button').forEach(button => {
    button.setAttribute('aria-current', button.dataset.page === page ? 'page' : 'false');
  });
  if (sheet.open && (sheetView === 'details' || sheetView === 'resources')) {
    if (sheetBatch !== state.batch) {
      closeSheet();
      toast('Выбрана новая группа ботов.');
    } else {
      const top = sheet.scrollTop;
      $('#sheet-body').innerHTML = sheetView === 'details' ? botDetails() : heading('Сводка') + resources();
      sheet.scrollTop = top;
    }
  }
  updateBack();
}

function heading(title) {
  return `<div class="sheet-head"><h2 id="sheet-title">${esc(title)}</h2>
    <button class="circle" type="button" aria-label="Закрыть" data-action="close">${icon('close')}</button></div>`;
}
function botDetails() {
  const b = state.bots.find(item => item.id === selected);
  if (!b) return heading('Бот не найден');
  return `${heading(b.nick)}<div class="identity">${avatar(b.id)}
    <div><b>${modes[b.mode]}</b><small>${esc(b.endpoint)}</small></div>${badge(b)}</div>
    <div class="box mission">
      <div class="line"><strong>${b.alive ? 'Статус' : 'Последний статус'}</strong>
        ${hasProgress(b) ? `<small>Этап ${b.stage} из ${b.total}</small>` : ''}</div>
      ${hasProgress(b) ? progress(b.stage,b.total) : ''}
      <p>${esc(b.completed ? 'Обучение пройдено' : b.task || b.label)}</p>
      ${b.action ? `<small>${esc(b.action)}</small>` : ''}
      ${b.problem ? `<p class="warn">${esc(b.problem)}</p>` : ''}
    </div>
    <div class="vitals">
      <span>${icon('heart',17)}Здоровье<b>${available(b.health)}</b></span>
      <span>${icon('wallet',17)}Баланс<b>${available(b.money,' ₽')}</b></span>
      <span>${icon('chip',17)}RAM<b>${available(b.ram,' МиБ')}</b></span>
    </div>
    <div class="box info">
      ${row('Координаты', b.position ? b.position.map(n => n.toFixed(2)).join(', ') : '—')}
      ${b.remaining != null ? row('До цели', available(b.remaining,' м')) : ''}
      ${row('Подключение', b.proxy ? 'SOCKS5' : 'Напрямую')}
    </div>
    <h3>Последние события</h3>${events(b)}
    ${b.alive ? `<button class="btn danger wide" data-action="stop-one">${icon('stop',18)}Остановить бота</button>` : ''}`;
}

function showSheet(view, body) {
  sheetView = view;
  sheetBatch = state?.batch;
  $('#sheet-body').innerHTML = body;
  $('#sheet-error').hidden = true;
  if (!sheet.open) {
    sheet.showModal();
    document.body.classList.add('modal');
  }
  sheet.scrollTop = 0;
  updateBack();
}

function closeSheet() {
  sheet.close();
  sheetView = '';
  $('#sheet-body').replaceChildren();
  document.body.classList.remove('modal');
  updateBack();
}

function confirmStop(one) {
  const bot = one && state.bots.find(b => b.id === selected);
  if (one && !bot) return closeSheet();
  showSheet(one ? 'stop' : 'stop_all', heading(one ? 'Остановить бота?' : 'Остановить всех?') +
    `<p>${one ? esc(bot.nick) + ' отключится от сервера.' :
      'Все боты отключатся от сервера. Очередь запуска тоже остановится.'}</p>
    ${demo ? '<p class="muted">В деморежиме меняются только данные на экране.</p>' : ''}
    <div class="buttons"><button class="btn secondary" data-action="cancel">Отмена</button>
    <button class="btn danger" data-action="confirm">Остановить</button></div>`);
}

function sourceRow(index, mode) {
  return `<fieldset class="account">
    <legend>Персонаж ${index + 1}</legend>
    <label>Ник<input required class="nick" autocomplete="off" autocapitalize="off" spellcheck="false"
      placeholder="Name_Surname" pattern="[A-Za-z]+_[A-Za-z]+" maxlength="20"></label>
    <label>Способ входа<select class="source">
      <option value="saved">Сохранённый пароль</option>
      ${mode === 'slava' ? '<option value="new">Новая регистрация</option>' : ''}
      ${demo ? '' : '<option value="password">Ввести пароль</option>'}
    </select></label>
    <div class="pass"></div>
  </fieldset>`;
}

function launch(mode) {
  const endpoint = state.endpoint;
  showSheet('launch', heading('Новый запуск') + `
    <form id="launch" autocomplete="off" method="dialog">
      <div class="mode-tabs">${Object.entries(modes).map(([key,title]) =>
        `<button type="button" data-mode="${key}" aria-pressed="${key === mode}">${title}</button>`).join('')}</div>
      <p class="muted" id="mode-info"></p>
      <label id="slava-options">Способ запуска<select id="slava-method">
        <option value="quick">Автоматически · 1 персонаж</option>
        <option value="new_only">Дядя Слава 2 · Новый аккаунт</option>
        <option value="pairs">Дядя Слава 2 · 10×2 сохранённых</option>
        <option value="manual">Вручную · свой сервер и аккаунты</option>
      </select></label>
      <label>Сервер<input id="endpoint" placeholder="IPv4:порт" maxlength="24" autocomplete="off"
        spellcheck="false" autocapitalize="off" value="${esc(endpoint)}" required></label>
      <div class="line count"><label for="count">Количество ботов</label><div class="stepper">
        <button type="button" aria-label="Уменьшить" data-step="-1">${icon('minus',18)}</button>
        <input id="count" type="number" inputmode="numeric" min="1" value="1" required>
        <button type="button" aria-label="Увеличить" data-step="1">${icon('plus',18)}</button></div></div>
      <div id="accounts"></div>
      <div id="pairs" aria-live="polite" hidden></div>
      <p class="muted" id="launch-hint">${demo ? 'Деморежим. Используйте вымышленные данные. Данные останутся на этом устройстве до перезагрузки.' :
        'Пароли хранятся на хостинге. Для регистрации бот создаст пароль сам.'}</p>
      <button type="submit" class="btn primary wide">${icon('play',18)}${demo ? 'Попробовать запуск' : 'Запустить ботов'}</button>
    </form>`);
  setMode(mode);
}

function setMode(mode) {
  const form = $('#launch');
  if (mode === form.dataset.mode) return;
  form.dataset.mode = mode;
  form.querySelectorAll('[data-mode]').forEach(b => b.setAttribute('aria-pressed', b.dataset.mode === mode));
  $('#slava-options').hidden = mode !== 'slava';
  $('#slava-method').value = 'quick';
  configureLaunch();
}

async function configureLaunch() {
  const form = $('#launch');
  const mode = form.dataset.mode;
  const method = mode === 'slava' ? $('#slava-method').value : 'manual';
  const paired = method === 'pairs';
  const newOnly = method === 'new_only';
  const slava3 = mode === 'slava3';
  const fixed = method !== 'manual' || slava3;
  $('#sheet-error').hidden = true;
  $('#mode-info').textContent = paired ? 'По два сохранённых персонажа на 10 серверах. Проверьте адреса и ники. Пауза между запусками — 10 секунд.' :
    newOnly ? 'Бот сам выберет сервер, ник и пароль. Если ник занят, он выберет другой. Сюжет начнётся после подтверждения регистрации. После выхода владелец получит account.json с паролем.' :
    mode === 'slava' && !fixed ? 'Укажите сервер и данные персонажей.' : modesInfo[mode];
  $('#endpoint').disabled = fixed;
  $('#endpoint').closest('label').hidden = fixed;
  const count = $('#count');
  count.max = fixed ? 1 : state.limits[mode];
  count.value = 1;
  $('.count').hidden = Number(count.max) === 1;
  $('#accounts').replaceChildren();
  changeCount();
  const box = $('#pairs');
  const submit = form.querySelector('[type=submit]');
  $('#launch-hint').hidden = (paired || newOnly || slava3) && !demo;
  submit.disabled = paired;
  submit.innerHTML = icon('play',18) + (demo ? 'Попробовать запуск' : paired ? 'Запустить 20 ботов' :
    slava3 ? 'Запустить 50 ботов' :
    newOnly ? 'Создать аккаунт и начать сюжет' : 'Запустить ботов');
  box.hidden = !paired;
  box.replaceChildren();
  form.pairPlan = null;
  if (!paired) return;
  const loading = document.createElement('p');
  loading.textContent = 'Подбираю пары из сохранённых профилей…';
  box.append(loading);
  try {
    const {pairs} = await request({action: 'preview_pairs', batch: sheetBatch});
    if (!loading.isConnected) return;
    box.innerHTML = pairs.map(({endpoint, nicks}, i) =>
      `<div><b>${i + 1}. ${esc(endpoint)}</b><small>${nicks.map(esc).join(' · ')}</small></div>`).join('');
    form.pairPlan = pairs;
    submit.disabled = false;
  } catch (e) {
    loading.textContent = e.message;
    loading.className = 'warn';
  }
}
function changeCount(delta = 0) {
  const mode = $('#launch').dataset.mode;
  const count = $('#count');
  const n = Math.min(Number(count.max), Math.max(1, Math.trunc(Number(count.value) + delta)));
  count.value = n;
  $('[data-step="-1"]').disabled = n <= 1;
  $('[data-step="1"]').disabled = n >= Number(count.max);
  if (mode === 'auto' || $('#endpoint').disabled) return;
  const list = $('#accounts');
  while (list.children.length > n) list.lastChild.remove();
  while (list.children.length < n) list.insertAdjacentHTML('beforeend', sourceRow(list.children.length, mode));
}

function submitLaunch(event) {
  event.preventDefault();
  if ($('#launch').dataset.mode === 'slava3') {
    return mutate({action: 'start_slava_v3'}, demo ? 'Демо запущено' : 'Выбираем 10 случайных серверов для 50 ботов');
  }
  if ($('#slava-method').value === 'new_only') {
    return mutate({action: 'start_slava_new'}, demo ? 'Демо запущено' : 'Подбираем сервер для нового персонажа');
  }
  if ($('#slava-method').value === 'pairs') {
    const pairs = $('#launch').pairPlan;
    if (pairs) mutate({action: 'start_pairs', pairs}, demo ? 'Демо запущено' : 'Запуск 10×2 начат');
    return;
  }
  const accounts = Array.from(document.querySelectorAll('.account'), row => ({
    nick: row.querySelector('.nick').value.trim(), source: row.querySelector('.source').value,
    password: row.querySelector('input[type=password]')?.value,
  }));
  mutate({action: 'start', mode: $('#launch').dataset.mode, count: Number($('#count').value),
    quick: $('#endpoint').disabled, endpoint: $('#endpoint').disabled ? '' : $('#endpoint').value.trim(), accounts}, demo ? 'Демо запущено' : 'Очередь запуска создана');
}


function previewAction(data) {
  let slava3 = false;
  if (data.action === 'start_slava_new') {
    data = {action: 'start', mode: 'slava', count: 1, quick: true, accounts: [{nick: 'Roman_Lesov'}]};
  }
  if (data.action === 'start_slava_v3') {
    slava3 = true;
    const demoNames = ['Volkov', 'Petrov', 'Sokolov', 'Lebedev', 'Morozov'];
    data = {action: 'start', mode: 'slava', count: 50, quick: true,
      accounts: Array.from({length: 50}, (_, i) => ({
        endpoint: `192.0.2.${Math.floor(i / 5) + 1}:7777`,
        nick: 'Alex_' + demoNames[i % 5] + (i >= 5 ? i : '')}))};
  }
  if (data.action === 'preview_pairs') {
    const names = ['Volkov', 'Petrov', 'Sokolov', 'Lebedev', 'Morozov', 'Orlov', 'Smirnov', 'Popov', 'Ivanov', 'Gromov'];
    return {pairs: names.map((name, i) => ({
      endpoint: `192.0.2.${i + 1}:7777`, nicks: ['Alex_' + name, 'Mark_' + name]
    }))};
  }
  if (data.action === 'stop' || data.action === 'stop_all') {
    for (const b of state.bots) {
      if (!b.alive || (data.action === 'stop' && b.id !== data.id)) continue;
      Object.assign(b, {alive: false, online: false, ram: null, label: 'Остановлен'});
      b.events.push('Процесс остановлен');
    }
    state.memory.used = 39 + state.bots.reduce((sum, b) => sum + (b.ram || 0), 0);
  } else if (data.action === 'settings') {
    state.settings[data.name] = data.enabled;
  } else if (data.action === 'start' || data.action === 'start_pairs') {
    state.paired = data.action === 'start_pairs';
    state.randomServers = slava3;
    state.multiServer = state.paired || slava3;
    const accounts = state.paired ? data.pairs.flatMap(({endpoint, nicks}) => nicks.map(nick => ({endpoint, nick}))) : data.accounts;
    const count = state.paired ? accounts.length : data.count;
    const mode = state.paired ? 'slava' : data.mode;
    const template = demoState();
    const endpoint = state.paired ? '' : data.quick ? template.endpoint : data.endpoint;
    state.bots = Array.from({length: count}, (_, i) => ({
      ...template.bots[i % template.bots.length], id: i + 1, mode, endpoint: accounts[i]?.endpoint || endpoint,
      nick: accounts[i]?.nick || template.bots[i].nick, alive: true, online: true,
      label: 'В игре', task: mode === 'slava' ? 'Подойти к дяде Славе' : '',
      stage: mode === 'slava' ? 1 : null, action: '', proxy: state.settings.proxy,
      remaining: null, events: ['Подключение к серверу', 'Вход подтверждён'], ram: 42,
    }));
    state.total = count;
    state.endpoint = endpoint;
    const used = 39 + 42 * count, limit = state.paired ? 1536 : slava3 ? 4096 : 512, reserve = Math.floor(limit / 5);
    state.memory = {used, limit, reserve, slots: Math.max(0, Math.floor((limit - used - reserve) / 48))};
  }
  return state;
}

async function request(data) {
  if (demo) return data ? previewAction(data) : state;
  if (!initData || expired) throw Error('Откройте панель заново через Telegram.');
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), data ? 60000 : 10000);
  try {
    const response = await fetch(data ? './api/action' : './api/state', {
      method: data ? 'POST' : 'GET', cache: 'no-store', credentials: 'omit',
      redirect: 'error', signal: controller.signal,
      headers: {'X-Telegram-Init-Data': initData, ...data && {'Content-Type': 'application/json'}},
      body: data ? JSON.stringify(data) : undefined,
    });
    const body = await response.json();
    if (response.status === 401 || response.status === 403) expired = true;
    if (!response.ok) throw Error(body.error || 'Ошибка сервера.');
    return body;
  } catch (e) {
    if (e instanceof TypeError || e instanceof SyntaxError || e.name === 'AbortError') {
      throw Error('Нет ответа от RakBot. Проверьте соединение и обновите панель.');
    }
    throw e;
  } finally { clearTimeout(timer); }
}

function toast(message) {
  clearTimeout(toastTimer);
  const el = $('#toast');
  el.textContent = message;
  el.hidden = false;
  toastTimer = setTimeout(() => el.hidden = true, 2900);
}

function connection() {
  const button = $('#connection');
  button.className = 'pill ' + (demo ? 'demo' : offline ? 'lost' : 'online');
  button.textContent = demo ? 'Деморежим' : offline ? 'Нет связи' : 'На связи';
}

async function refresh(notify = false) {
  if (pending || loading) return;
  const version = revision;
  loading = true;
  $('#refresh').classList.add('spin');
  try {
    const next = await request();
    if (version !== revision) return;
    offline = false;
    const changed = !state || JSON.stringify(state) !== JSON.stringify(next);
    if (state && next.batch !== state.batch) filter = 'all';
    state = next;
    if (changed || notify) render();
    if (notify) toast(demo ? 'Открыт деморежим' : 'Данные обновлены');
  } catch (e) {
    if (version !== revision) return;
    if (expired || !state) {
      if (sheet.open) closeSheet();
      state = null;
      panel.innerHTML = `<section class="empty box">${icon('alert',30)}<h2>Панель недоступна</h2>
        <p>${esc(e.message)}</p>${expired ? '' : '<button class="btn primary" data-action="refresh">Повторить</button>'}</section>`;
    } else if (notify || !offline) toast(e.message);
    offline = true;
  } finally {
    connection();
    loading = false;
    setTimeout(() => $('#refresh').classList.remove('spin'), 450);
  }
}

async function mutate(data, success) {
  if (pending || !state) return;
  pending = true;
  revision++;
  document.body.classList.add('pending');
  $('#sheet-error').hidden = true;
  try {
    state = await request({...data, batch: sheet.open ? sheetBatch : state.batch});
    if (sheet.open) closeSheet();
    if (['start', 'start_pairs', 'start_slava_new', 'start_slava_v3'].includes(data.action)) filter = 'all';
    offline = false;
    render();
    connection();
    if (app?.isVersionAtLeast?.('6.1')) app.HapticFeedback?.notificationOccurred('success');
    toast(success);
  } catch (e) {
    if (sheet.open) {
      $('#sheet-error').textContent = e.message;
      $('#sheet-error').hidden = false;
      $('#sheet-error').scrollIntoView({block: 'nearest'});
    } else toast(e.message);
  } finally {
    document.body.classList.remove('pending');
    pending = false;
    if (!demo) refresh();
  }
}

function updateBack() {
  if (!app?.isVersionAtLeast?.('6.1')) return;
  if (sheet.open || page !== 'bots') app.BackButton.show();
  else app.BackButton.hide();
}

function goTo(next) {
  if (!state || pending) return;
  page = next;
  render();
  window.scrollTo(0, 0);
}

function back() {
  if (pending) return;
  if (!sheet.open) goTo('bots');
  else if (sheetView === 'stop' && sheetBatch === state?.batch) showSheet('details', botDetails());
  else closeSheet();
}

document.addEventListener('click', event => {
  if (pending) return;
  if (event.target === sheet) {
    const r = sheet.getBoundingClientRect();
    if (event.clientY < r.top || event.clientY > r.bottom || event.clientX < r.left || event.clientX > r.right) back();
    return;
  }
  const button = event.target.closest('button');
  if (!button) return;
  const {action, bot, page: next, launch: mode, step, mode: tab, setting} = button.dataset;
  if (action === 'refresh') return refresh(true);
  if (action === 'close') return closeSheet();
  if (action === 'connection') {
    if (demo) showSheet('demo', heading('Деморежим') +
      '<p>Здесь показаны вымышленные боты. Можно изучить карточки, остановить группу и попробовать запуск.</p><p class="muted">Для управления своими ботами откройте RakBot через /start в личном чате Telegram.</p><button class="btn primary wide" data-action="reset">Сбросить демо</button>');
    else if (offline) refresh(true);
    else toast('Подключено к RakBot. Обновление каждые 5 секунд.');
    return;
  }
  if (!state) return;
  if (next) return goTo(next);
  if (bot) {
    selected = Number(bot);
    return showSheet('details', botDetails());
  }
  if (mode) return launch(mode);
  if (step) return changeCount(Number(step));
  if (tab) return setMode(tab);
  if (setting) return mutate({action:'settings', name:setting, enabled:!state.settings[setting]}, 'Настройка сохранена');
  switch (action) {
    case 'resources': return showSheet('resources', heading('Сводка') + resources());
    case 'stop-all': return confirmStop(false);
    case 'stop-one': return confirmStop(true);
    case 'cancel': return back();
    case 'confirm': return mutate({action: sheetView, id: selected}, sheetView === 'stop' ? 'Бот остановлен' : 'Группа остановлена');
    case 'reset':
      if (demo) {
        closeSheet();
        state = demoState();
        filter = 'all';
        goTo('bots');
      }
  }
});

document.addEventListener('change', event => {
  const field = event.target;
  if (field.id === 'filter') {
    filter = field.value;
    render();
  } else if (field.id === 'count') changeCount();
  else if (field.id === 'slava-method') configureLaunch();
  else if (field.classList.contains('source')) {
    field.closest('fieldset').querySelector('.pass').innerHTML = field.value === 'password' ?
      '<label>Игровой пароль<input type="password" maxlength="128" autocomplete="off" required></label>' : '';
  }
});
sheet.addEventListener('cancel', e => { e.preventDefault(); back(); });
sheet.addEventListener('submit', submitLaunch);
$('nav').innerHTML = Object.entries(pages).map(([name,label]) =>
  `<button data-page="${name}">${icon(name,22)}${label}</button>`).join('');
$('#refresh').innerHTML = icon('refresh',19);
if (initData) {
  app.ready();
  app.expand();
  if (app.isVersionAtLeast('6.1')) {
    app.BackButton.onClick(back);
    app.setBackgroundColor('#0e0e15');
  }
  if (app.isVersionAtLeast('6.9')) app.setHeaderColor('#0e0e15');
  if (app.isVersionAtLeast('7.10')) app.setBottomBarColor('#15151f');
}
if (demo) render();
refresh();
if (!demo) {
  const poll = () => {
    if (!document.hidden && !expired && !['launch', 'stop', 'stop_all'].includes(sheetView)) refresh();
  };
  document.addEventListener('visibilitychange', poll);
  setInterval(poll, 5000);
}
