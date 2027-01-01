// Video-wall client: registers itself, then shows whatever the server says belongs on it.
const wall = document.getElementById('wall'), over = document.getElementById('over'), link = document.getElementById('link');
const params = new URLSearchParams(location.search);
let key = localStorage.getItem('corp-wall-key');
if (!key) {
  // getRandomValues also works without TLS, where crypto.randomUUID does not exist.
  key = [...crypto.getRandomValues(new Uint8Array(32))].map((b) => b.toString(16).padStart(2, '0')).join('');
  localStorage.setItem('corp-wall-key', key);
}
let data = null, index = 0, requestPage = 0, turn = 0, takeover = null, retry = 0, loading = 0, tickerText = '', shape = '';

function h(tag, cls, ...children) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  el.append(...children.flat().filter((c) => c != null && c !== false));
  return el;
}
const mine = (rows) => rows.filter((_, i) => i % data.display.screen_count === data.display.screen_index);
const criticals = () => data.announcements.filter((a) => a.priority === 'critical');
const news = () => mine(data.announcements.filter((a) => a.priority !== 'critical'));
const label = { urgent: 'Urgent', critical: 'Critical' };

function article(a) {
  return h('article', `news ${a.priority}`, label[a.priority] && h('div', 'flag', label[a.priority]), h('h1', '', a.title), a.body && h('p', '', a.body), a.author && h('div', 'by', a.author.full_name));
}
function requestItem(r) {
  const who = [r.department?.name, r.assignee?.full_name].filter(Boolean).join(', ');
  const status = r.status.replace('_', ' ');
  return h('li', '', h('div', 'what', r.title), h('div', 'meta', label[r.priority] && h('b', r.priority, label[r.priority]), label[r.priority] && ' ', r.overdue && h('b', 'urgent', 'Overdue '), `${r.number} `, who && `for ${who}, `, h('b', r.status === 'new' ? '' : 'working', status)));
}

/** Shrinks text until the block fits, so a long announcement is never cut off. */
function fit(el) {
  let size = 1;
  const parts = [...el.querySelectorAll('h1, p')].map((p) => [p, parseFloat(getComputedStyle(p).fontSize)]);
  while (el.scrollHeight > el.clientHeight + 1 && size > 0.3) {
    size -= 0.05;
    for (const [p, base] of parts) p.style.fontSize = `${base * size}px`;
  }
}

function build() {
  const d = data.display;
  document.documentElement.dataset.theme = d.theme;
  document.documentElement.style.setProperty('--scale', d.text_scale);
  const layout = d.layout === 'split' && !d.show_requests ? 'focus' : d.layout;
  wall.className = layout;
  const departments = data.departments.length ? h('span', 'deps', data.departments.join(', ')) : null;
  const stage = h('div', 'stage');
  if (layout === 'ticker') stage.append(h('div', 'bigclock'));
  if (layout === 'split' || layout === 'focus') stage.append(h('div', 'news slot'));
  if (layout === 'split' || layout === 'board') stage.append(h('section', 'requests', h('h2', '', 'Requests', h('span')), h('ol')));
  wall.replaceChildren(h('header', '', h('div', 'org', data.organisation, departments), d.show_clock && layout !== 'ticker' && h('div', 'clock')), stage, h('footer'));
  tickerText = '';
}

function drawNews() {
  const slot = wall.querySelector('.slot');
  if (!slot) return;
  const items = news();
  index %= Math.max(items.length, 1);
  const a = items[index];
  slot.className = `news slot ${a?.priority || ''}`;
  slot.replaceChildren(...(a ? [...article(a).childNodes] : [h('div', 'idle', 'No announcements at the moment')]));
  if (items.length > 1) slot.append(h('div', 'dots', items.map((_, i) => h('i', i === index ? 'on' : ''))));
  fit(slot);
}
function drawRequests() {
  const list = wall.querySelector('.requests ol');
  if (!list) return;
  const items = mine(data.requests);
  const pages = [[]];
  list.replaceChildren();
  for (const r of items) { // measure, so each page holds as many as this screen can show
    const el = requestItem(r);
    list.append(el);
    if (list.scrollHeight > list.clientHeight + 1 && pages.at(-1).length) { pages.push([]); list.replaceChildren(el); }
    pages.at(-1).push(el);
  }
  requestPage %= pages.length;
  list.replaceChildren(...(items.length ? pages[requestPage] : [h('li', 'idle', 'No open requests')]));
  wall.querySelector('.requests h2 span').textContent = pages.length > 1 ? `${requestPage + 1} of ${pages.length}` : items.length || '';
}
function drawTicker() {
  const footer = wall.querySelector('footer');
  const items = data.messages.map((m) => [m.priority, `${m.channel || ''}`, `${m.sender ? `${m.sender.full_name}: ` : ''}${m.body}`]);
  if (data.display.layout === 'ticker' || data.display.layout === 'board') items.unshift(...news().map((a) => [a.priority, a.title, a.body]));
  footer.hidden = !data.display.show_ticker || !items.length;
  const text = JSON.stringify(items) + data.display.ticker_speed;
  if (footer.hidden || text === tickerText) return; // unchanged: do not restart the scroll
  tickerText = text;
  const strip = h('div', '', items.map(([p, head, body]) => h('span', p, h('b', '', head), body)));
  footer.replaceChildren(strip);
  strip.style.animation = `ticker ${(innerWidth + strip.scrollWidth) / data.display.ticker_speed}s linear infinite`;
}
function drawOver() {
  const list = criticals();
  const a = takeover || list[turn % Math.max(list.length, 1)];
  over.hidden = !a;
  if (!a) return;
  over.className = a.priority;
  const el = article(a);
  el.classList.remove('urgent');
  el.style.maxHeight = '100%';
  over.replaceChildren(el);
  fit(el);
}
function draw() {
  const next = JSON.stringify([data.display, data.departments, data.organisation]);
  if (next !== shape) { shape = next; build(); }
  drawNews(); drawRequests(); drawTicker(); drawOver(); tick();
}
function tick() {
  if (!data) return;
  const now = new Date(), time = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  const clock = wall.querySelector('.clock'), big = wall.querySelector('.bigclock');
  clock?.replaceChildren(h('span', '', now.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long' })), time);
  big?.replaceChildren(time, h('small', '', now.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' })));
}
let rotation = 0;
function rotate() {
  clearTimeout(rotation);
  const seconds = data ? (criticals().length ? criticals()[turn % criticals().length] : news()[index])?.duration || data.display.duration : 5;
  rotation = setTimeout(() => {
    if (data) { index++; requestPage++; turn++; drawNews(); drawRequests(); if (!takeover) drawOver(); }
    rotate();
  }, seconds * 1000);
}

async function load() {
  const response = await fetch('/api/wall/state', { headers: { 'X-Device-Key': key } });
  if (response.status === 401) return false;
  if (!response.ok) throw new Error(response.status);
  data = await response.json();
  draw();
  return true;
}
function refresh() {
  clearTimeout(loading);
  loading = setTimeout(() => load().catch(() => {}), 150);
}
function show(item, seconds) {
  takeover = item;
  clearTimeout(show.timer);
  if (item) show.timer = setTimeout(() => show(null), seconds * 1000);
  if (data) drawOver();
}

async function pair() {
  data = null; shape = ''; over.hidden = true;
  for (;;) {
    try {
      const r = await fetch('/api/wall/register', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ key, name: (params.get('name') || 'Video wall').slice(0, 120) }) });
      const device = await r.json();
      link.hidden = true;
      if (device.status === 'approved') return;
      wall.replaceChildren(h('div', 'pair', h('div', 'logo'), ...(device.status === 'revoked' ? [h('h1', '', 'This display has been blocked'), h('p', '', 'An administrator can approve it again.')] : !device.pairing_code ? [h('h1', '', device.error?.message || 'This display cannot be registered')]
        : [h('h1', '', 'Approve this display'), h('strong', '', device.pairing_code), h('p', '', 'In CORP administration, open Displays and computers and approve this code.')])));
    } catch { link.hidden = false; }
    await new Promise((r) => setTimeout(r, 4000));
  }
}
async function connect() {
  try {
    if (!await load()) { await pair(); await load(); }
  } catch { return again(); }
  const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
  let alive = 0;
  const watch = () => { clearTimeout(alive); alive = setTimeout(() => ws.close(), 50000); };
  ws.onopen = () => ws.send(JSON.stringify({ type: 'auth', device_key: key }));
  ws.onmessage = (e) => {
    watch();
    const { event, data: d } = JSON.parse(e.data);
    if (event === 'ready') { retry = 0; link.hidden = true; refresh(); }
    if (event === 'wall.refresh') refresh();
    if (event === 'wall.reload') location.reload();
    if (event === 'wall.clear') show(null);
    if (event === 'wall.show') show(d, d.duration);
    if (event === 'wall.identify' && data) show({ title: data.device.name, body: `Screen ${data.display.screen_index + 1} of ${data.display.screen_count}`, priority: 'normal' }, 10);
  };
  ws.onclose = () => { clearTimeout(alive); again(); };
}
function again() {
  link.hidden = false;
  setTimeout(connect, Math.min(30000, 1000 * 2 ** retry++) * (0.5 + Math.random() / 2));
}

setInterval(tick, 1000);
setInterval(() => data && refresh(), 60000); // catches announcements that end or expire
addEventListener('resize', () => { tickerText = ''; if (data) draw(); });
document.addEventListener('click', () => (document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen().catch(() => {})));
// Keep the panel awake where the browser allows it.
const awake = () => document.visibilityState === 'visible' && navigator.wakeLock?.request('screen').catch(() => {});
document.addEventListener('visibilitychange', awake); awake();
rotate();
connect();
