import { ask, button, confirm, del, field, get, h, patch, post, session, show, table, tag, toast, values, when, words } from './lib.js';

const app = document.getElementById('app');
let me = null, counts = {}, socket = null, retry = 0, main = null, refreshTimer = 0;
const PRIORITIES = [['normal', 'Normal'], ['urgent', 'Urgent'], ['critical', 'Critical']];
const tone = { normal: '', urgent: 'warn', critical: 'bad', new: 'warn', acknowledged: '', in_progress: '', completed: 'good', rejected: 'bad', cancelled: '', approved: 'good', pending: 'warn', revoked: 'bad', active: 'good', disabled: 'bad' };
const state = (s) => tag(words(s), tone[s]);
const departments = () => get('/departments');
const choices = (rows, none) => [...(none ? [['', none]] : []), ...rows.map((r) => [r.id, r.full_name || r.name])];
const page = (title, actions, ...content) => main.replaceChildren(h('div', { class: 'head' }, h('h1', {}, title), h('div', { class: 'row' }, actions)), ...content.flat().filter(Boolean));
const panel = (title, ...content) => h('section', { class: 'panel' }, title && h('h2', {}, title), content);

// --- Pages -------------------------------------------------------------------
async function overview() {
  const o = await get('/admin/overview');
  const fig = (label, value, alert) => h('div', { class: alert && value ? 'alert' : '' }, h('b', {}, value), label);
  const peak = Math.max(1, ...o.messages_by_day.map((d) => d.count));
  const most = Math.max(1, ...Object.values(o.requests_by_status));
  const day = (d) => new Date(d + 'T12:00').toLocaleDateString([], { day: 'numeric', month: 'short' });
  page('Overview', [button('Announce', announce, 'primary')],
    h('div', { class: 'figures' }, fig(`of ${o.employees} employees online`, o.online), fig('messages in 24 hours', o.messages_24h),
      fig('open requests', o.open_requests), fig('overdue requests', o.overdue_requests, true), fig('live announcements', o.active_announcements), fig('moderation records to review', o.moderation_unreviewed)),
    h('div', { class: 'columns', style: { marginBottom: '18px' } },
      panel('Messages per day', h('div', { class: 'cols' }, o.messages_by_day.map((d) => h('button', { type: 'button', 'aria-label': `${day(d.date)}: ${d.count} messages` },
        h('span', { class: 'tip' }, `${day(d.date)}: ${d.count}`), h('i', { style: { height: `${(d.count / peak) * 88}%` } })))),
      h('div', { class: 'axis' }, h('span', {}, day(o.messages_by_day[0].date)), h('span', {}, `Highest: ${Math.max(...o.messages_by_day.map((d) => d.count))}`), h('span', {}, 'Today'))),
      panel('Requests by status', h('div', { class: 'bars' }, Object.entries(o.requests_by_status).flatMap(([s, n]) => [h('span', {}, words(s)),
        h('div', { class: 'track' }, n > 0 && h('div', { class: 'bar', style: { width: `${(n / most) * 85}%` } }), h('span', {}, n))])))),
    panel('Connected now', table([['Person or display', (c) => c.user?.full_name || c.device || '–'], ['Type', (c) => words(c.kind)], ['Computer', (c) => c.device || '–'], ['Address', (c) => c.ip], ['Since', (c) => when(c.since)]], o.connections, 'Nobody is connected.')));
}

async function employees() {
  const [users, deps] = await Promise.all([get('/users?include_inactive=true'), departments()]);
  const fields = (u) => [
    { name: 'full_name', label: 'Full name', value: u?.full_name, required: true, maxLength: 120 },
    ...(u ? [] : [{ name: 'username', label: 'Username', required: true, pattern: '[\\w.\\-]{2,64}', hint: 'Letters, digits, dots and hyphens.' }]),
    { name: 'password', label: u ? 'New password' : 'Temporary password', type: 'password', required: !u, minLength: 8, autocomplete: 'new-password', hint: u ? 'Leave empty to keep the current one. They will be asked to change it.' : 'At least 8 characters. They will be asked to change it.' },
    { name: 'employee_id', label: 'Employee ID', value: u?.employee_id }, { name: 'title', label: 'Job title', value: u?.title },
    { name: 'email', label: 'Email', value: u?.email }, { name: 'phone', label: 'Phone', value: u?.phone },
    { name: 'department_id', label: 'Department', type: 'select', number: true, value: u?.department?.id, options: choices(deps, 'None') },
    { name: 'role', label: 'Role', type: 'select', value: u?.role || 'employee', options: [['employee', 'Employee'], ['manager', 'Manager'], ['admin', 'Administrator']] },
  ];
  const edit = (u) => ask(u ? `Edit ${u.full_name}` : 'Add employee', fields(u), (v) => {
    if (u && !v.password) delete v.password;
    return u ? patch(`/users/${u.id}`, v) : post('/users', v);
  }).then((ok) => ok && render());
  const status = (u, s) => patch(`/users/${u.id}`, { status: s }).then(render);
  const activity = async (u) => {
    const a = await get(`/admin/users/${u.id}/activity`);
    show(`Activity: ${u.full_name}`, h('p', {}, `${a.messages_sent} messages sent, ${a.requests_created} requests created, ${a.requests_assigned} assigned, ${a.moderation_records} moderation records. Last seen ${when(a.last_seen_at)}.`),
      table([['When', (r) => when(r.created_at)], ['Action', (r) => r.action], ['Target', (r) => r.target, 'text']], a.log, 'No activity recorded.'));
  };
  const list = h('div');
  const draw = (q = '') => list.replaceChildren(table([
    ['Name', (u) => [h('b', {}, u.full_name), h('div', { class: 'muted small' }, [u.username, u.employee_id, u.title].filter(Boolean).join(' · '))]],
    ['Department', (u) => u.department?.name || '–'], ['Role', (u) => words(u.role)],
    ['Presence', (u) => (u.online ? tag(u.availability === 'dnd' ? 'Do not disturb' : words(u.availability), u.availability === 'available' ? 'good' : 'warn') : h('span', { class: 'muted' }, 'Offline'))],
    ['Account', (u) => state(u.status)],
    ['', (u) => [u.status !== 'active' && button(u.status === 'pending' ? 'Approve' : 'Enable', () => status(u, 'active')), ' ', button('Activity', () => activity(u), 'link'), button('Edit', () => edit(u), 'link'),
      u.status !== 'disabled' && u.id !== me.id && button('Disable', () => confirm(`Disable ${u.full_name}?`, 'They will be signed out everywhere. Their messages and requests are kept.', 'Disable account', () => patch(`/users/${u.id}`, { status: 'disabled' })).then((ok) => ok && render()), 'link')]],
  ], users.filter((u) => JSON.stringify([u.full_name, u.username, u.employee_id, u.department?.name]).toLowerCase().includes(q.toLowerCase()))
    .sort((a, b) => (b.status === 'pending') - (a.status === 'pending')), 'No employees match.'));
  draw();
  page('Employees', [h('input', { type: 'search', placeholder: 'Find an employee', 'aria-label': 'Find an employee', oninput: (e) => draw(e.target.value) }), button('Add employee', () => edit(), 'primary')], panel(null, list));
}

async function organisation() {
  const [deps, groups, users] = await Promise.all([departments(), get('/groups'), get('/users')]);
  const editDep = (d) => ask(d ? 'Edit department' : 'Add department', [{ name: 'name', label: 'Name', value: d?.name, required: true }, { name: 'description', label: 'Description', type: 'textarea', value: d?.description }],
    (v) => (d ? patch(`/departments/${d.id}`, v) : post('/departments', v))).then((ok) => ok && render());
  const editGroup = (g) => ask(g ? 'Edit team or list' : 'Add team or list', [{ name: 'name', label: 'Name', value: g?.name, required: true },
    { name: 'kind', label: 'Type', type: 'select', value: g?.kind || 'team', options: [['team', 'Team'], ['list', 'Distribution list']] },
    { name: 'department_id', label: 'Department', type: 'select', number: true, value: g?.department_id, options: choices(deps, 'None') },
    { name: 'member_ids', label: 'Members', type: 'picker', value: g?.members.map((m) => m.id), options: choices(users) }],
  (v) => (g ? patch(`/groups/${g.id}`, v) : post('/groups', v))).then((ok) => ok && render());
  const remove = (path, name) => confirm(`Delete ${name}?`, 'Its conversation is archived and stays in the records.', 'Delete', () => del(path)).then((ok) => ok && render());
  page('Departments and teams', [button('Add team or list', () => editGroup()), button('Add department', () => editDep(), 'primary')],
    panel('Departments', table([['Name', (d) => h('b', {}, d.name)], ['Description', (d) => d.description || '–', 'text'], ['Employees', (d) => d.members],
      ['', (d) => [button('Edit', () => editDep(d), 'link'), button('Delete', () => remove(`/departments/${d.id}`, d.name), 'link')]]], deps, 'Add the first department so that people can send it requests.')),
    panel('Teams and distribution lists', table([['Name', (g) => h('b', {}, g.name)], ['Type', (g) => (g.kind === 'team' ? 'Team' : 'Distribution list')], ['Members', (g) => g.members.map((m) => m.full_name).join(', ') || '–', 'text'],
      ['', (g) => [button('Edit', () => editGroup(g), 'link'), button('Delete', () => remove(`/groups/${g.id}`, g.name), 'link')]]], groups, 'No teams or lists yet.')));
}

async function channels() {
  const [rows, users] = await Promise.all([get('/conversations?all_channels=true'), get('/users')]);
  const edit = (c) => ask(c ? `Edit ${c.name}` : 'Add channel', c && c.kind !== 'channel' ? [{ name: 'show_on_walls', label: 'Show new messages on video walls', type: 'check', value: c.show_on_walls }] : [
    { name: 'name', label: 'Name', value: c?.name, required: true }, { name: 'description', label: 'Description', type: 'textarea', value: c?.description },
    { name: 'posting', label: 'Who can post', type: 'select', value: c?.posting || 'everyone', options: [['everyone', 'All members'], ['managers', 'Managers and administrators'], ['admins', 'Administrators only']] },
    { name: 'is_private', label: 'Private', hint: 'Only members can see it.', type: 'check', value: c?.is_private }, { name: 'show_on_walls', label: 'Show new messages on video walls', type: 'check', value: c?.show_on_walls },
    { name: 'member_ids', label: 'Members', type: 'picker', value: c?.members.map((m) => m.id), options: choices(users) }],
  (v) => (c ? patch(`/conversations/${c.id}`, v) : post('/conversations', { ...v, kind: 'channel' }))).then((ok) => ok && render());
  page('Channels', [button('Add channel', () => edit(), 'primary')], panel(null, table([['Name', (c) => [h('b', {}, c.name), c.description && h('div', { class: 'muted small' }, c.description)], 'text'], ['Type', (c) => words(c.kind)],
    ['Access', (c) => (c.kind === 'channel' ? (c.is_private ? 'Private' : 'Public') : 'Automatic')], ['Video walls', (c) => (c.show_on_walls ? 'Shown' : 'Not shown')], ['Status', (c) => (c.archived ? tag('Archived') : tag('Active', 'good'))],
    ['', (c) => [button('Edit', () => edit(c), 'link'), c.kind === 'channel' && button(c.archived ? 'Restore' : 'Archive', () => patch(`/conversations/${c.id}`, { archived: !c.archived }).then(render), 'link')]]], rows, 'No channels yet. Departments appear here once someone writes to them.')));
}

async function announce() {
  const [deps, templates] = await Promise.all([departments(), get('/templates')]);
  const start = { name: 'starts_at', label: 'Start', type: 'datetime-local', hint: 'Leave empty to publish now.' };
  const ok = await ask('New announcement', [{ name: 'title', label: 'Title', required: true, maxLength: 200 }, { name: 'body', label: 'Text', type: 'textarea', hint: templates.length ? `Templates: ${templates.map((t) => t.name).join(', ')}` : null },
    { name: 'priority', label: 'Priority', type: 'select', value: 'normal', options: PRIORITIES, hint: 'Critical fills every addressed video wall.' },
    { name: 'department_ids', label: 'Departments', type: 'picker', options: choices(deps), hint: 'Select none to address the whole office.' },
    { name: 'show_on_walls', label: 'Show on video walls', type: 'check', value: true }, { name: 'duration', label: 'Seconds on screen', type: 'number', min: 3, max: 3600, hint: 'Leave empty to use each display’s own setting.' },
    start, { name: 'expires_at', label: 'End', type: 'datetime-local', hint: 'Without an end it leaves the walls after a day.' }], (v) => post('/announcements', v), { label: 'Publish' });
  if (ok) { toast('Announcement saved'); render(); }
}

async function announcements() {
  const [rows, deps, templates] = await Promise.all([get('/announcements?include_all=true&limit=200'), departments(), get('/templates')]);
  const names = Object.fromEntries(deps.map((d) => [d.id, d.name]));
  const status = (a) => (a.withdrawn ? tag('Withdrawn') : !a.published ? tag(`Starts ${when(a.starts_at)}`, 'warn') : a.expires_at && new Date(a.expires_at) < new Date() ? tag('Ended') : tag('Live', 'good'));
  const readers = async (a) => {
    const r = await get(`/announcements/${a.id}/readers`);
    show(a.title, h('p', {}, `Read by ${r.readers.length} of ${r.audience} people.`), table([['Name', (x) => x.user.full_name], ['Read', (x) => when(x.read_at)]], r.readers, 'Nobody has opened it yet.'));
  };
  const template = (t) => ask(t ? `Edit ${t.name}` : 'Add template', [{ name: 'name', label: 'Name', value: t?.name, required: true, readOnly: !!t }, { name: 'title', label: 'Title', value: t?.title, hint: 'Used when it is sent as an announcement.' }, { name: 'body', label: 'Text', type: 'textarea', value: t?.body, required: true, hint: 'Write {name} where a value is filled in.' }], (v) => post('/templates', v)).then((ok) => ok && render());
  page('Announcements', [button('New announcement', announce, 'primary')],
    panel(null, table([['Announcement', (a) => [h('b', {}, a.title), h('div', { class: 'muted small' }, a.body)], 'text'], ['Priority', (a) => state(a.priority)],
      ['To', (a) => [...a.department_ids.map((d) => names[d] || 'Deleted department'), a.user_ids.length && `${a.user_ids.length} people`].filter(Boolean).join(', ') || 'Whole office'], ['By', (a) => a.author?.full_name || '–'], ['Status', status],
      ['', (a) => [button('Readers', () => readers(a), 'link'), !a.withdrawn && button('Withdraw', () => post(`/announcements/${a.id}/withdraw`).then(render), 'link')]]], rows, 'No announcements yet.')),
    panel('Message templates', table([['Name', (t) => h('b', {}, t.name)], ['Text', (t) => t.body, 'text'], ['', (t) => [button('Edit', () => template(t), 'link'), button('Delete', () => del(`/templates/${t.id}`).then(render), 'link')]]], templates, 'Templates save retyping routine messages.'), h('div', { style: { marginTop: '12px' } }, button('Add template', () => template()))));
}

async function requests() {
  const filter = requests.filter ||= { status: 'open', department_id: '', q: '' };
  const deps = await departments();
  const query = new URLSearchParams(Object.entries(filter).filter(([, v]) => v !== ''));
  const rows = await get(`/requests?limit=200&${query}`);
  const open = async (r) => {
    const d = await get(`/requests/${r.id}`);
    const text = (e) => ({ created: `created it for ${e.new}`, status: `changed it to ${words(e.new || '-').toLowerCase()}`, assigned: `moved it from ${e.old} to ${e.new}`, edited: `edited ${e.new}`, comment: 'commented' }[e.kind]);
    const step = (s) => ask(`${words(s)}: ${d.title}`, [{ name: 'comment', label: 'Comment', type: 'textarea' }], (v) => post(`/requests/${d.id}/status`, { ...v, status: s }), { label: words(s) }).then((ok) => { if (ok) { dialog.close(); render(); } });
    const dialog = show(`${d.number}: ${d.title}`, h('p', {}, state(d.status), ' ', state(d.priority), ' ', d.overdue && tag('Overdue', 'bad')), h('pre', {}, d.description),
      h('p', { class: 'muted small', style: { marginTop: '10px' } }, `From ${d.requester?.full_name || 'a former employee'} to ${[d.department?.name, d.assignee?.full_name].filter(Boolean).join(' / ') || 'nobody'}. Due ${when(d.due_at)}.`),
      h('div', { class: 'row', style: { marginBottom: '12px' } }, d.allowed_statuses.map((s) => button(words(s), () => step(s)))),
      h('ul', { class: 'history' }, d.history.map((e) => h('li', {}, h('b', {}, e.actor?.full_name || 'System'), ` ${text(e)} `, h('span', { class: 'muted small' }, when(e.created_at)), e.text && h('div', {}, e.text)))));
  };
  const pick = (name, options, label) => h('select', { 'aria-label': label, onchange: (e) => { filter[name] = e.target.value; render(); } }, options.map(([v, t]) => h('option', { value: v, selected: String(v) === filter[name] }, t)));
  page('Requests', [h('input', { type: 'search', placeholder: 'Search requests', 'aria-label': 'Search requests', value: filter.q, onchange: (e) => { filter.q = e.target.value; render(); } }),
    pick('status', [['open', 'Open'], ['', 'Any status'], ...['new', 'acknowledged', 'in_progress', 'completed', 'rejected', 'cancelled'].map((s) => [s, words(s)])], 'Status'), pick('department_id', choices(deps, 'Any department'), 'Department')],
  panel(null, table([['Request', (r) => [h('b', {}, r.title), h('div', { class: 'muted small' }, `${r.number} from ${r.requester?.full_name || 'a former employee'}`)], 'text'], ['With', (r) => [r.department?.name, r.assignee?.full_name].filter(Boolean).join(' / ') || '–'], ['Priority', (r) => state(r.priority)], ['Status', (r) => state(r.status)],
    ['Due', (r) => [when(r.due_at), ' ', r.overdue && tag('Overdue', 'bad')]], ['Updated', (r) => when(r.updated_at)], ['', (r) => button('Open', () => open(r), 'link')]], rows, 'No requests match these filters.')));
}

async function devices() {
  const [rows, deps] = await Promise.all([get('/admin/devices'), departments()]);
  const walls = rows.filter((d) => d.kind === 'wall'), others = rows.filter((d) => d.kind !== 'wall');
  const status = (d, s) => patch(`/admin/devices/${d.id}`, { status: s }).then(render);
  const configure = (d) => ask(`Display: ${d.name}`, [{ name: 'name', label: 'Name', value: d.name, required: true },
    { name: 'layout', label: 'Layout', type: 'select', value: d.display.layout, options: [['split', 'Announcements beside requests'], ['focus', 'Announcements full screen'], ['board', 'Request board'], ['ticker', 'Clock and scrolling messages']] },
    { name: 'theme', label: 'Theme', type: 'select', value: d.display.theme, options: [['dark', 'Dark'], ['light', 'Light']] },
    { name: 'department_ids', label: 'Departments', type: 'picker', value: d.display.department_ids, options: choices(deps), hint: 'Select none to show every department.' },
    { name: 'duration', label: 'Seconds per announcement', type: 'number', min: 3, max: 3600, value: d.display.duration, required: true },
    { name: 'text_scale', label: 'Text size', type: 'number', min: .5, max: 3, step: .1, value: d.display.text_scale, required: true, hint: '1 is normal.' },
    { name: 'ticker_speed', label: 'Scrolling speed', type: 'number', min: 20, max: 600, value: d.display.ticker_speed, required: true, hint: 'Pixels per second.' },
    { name: 'screen_count', label: 'Screens sharing the content', type: 'number', min: 1, max: 64, value: d.display.screen_count, required: true, hint: 'Above 1, announcements and requests are divided between the screens.' },
    { name: 'screen_number', label: 'This screen’s number', type: 'number', min: 1, max: 64, value: d.display.screen_index + 1, required: true },
    { name: 'show_requests', label: 'Show requests', type: 'check', value: d.display.show_requests }, { name: 'show_ticker', label: 'Show scrolling messages', type: 'check', value: d.display.show_ticker }, { name: 'show_clock', label: 'Show clock', type: 'check', value: d.display.show_clock }],
  ({ name, screen_number, ...display }) => patch(`/admin/devices/${d.id}`, { name, display: { ...display, screen_index: screen_number - 1 } })).then((ok) => ok && render());
  const command = (body) => post('/admin/displays/command', body);
  const showText = () => ask('Show on video walls now', [{ name: 'title', label: 'Text', required: true }, { name: 'body', label: 'Detail', type: 'textarea' }, { name: 'priority', label: 'Priority', type: 'select', value: 'normal', options: PRIORITIES }, { name: 'duration', label: 'Seconds', type: 'number', min: 3, max: 3600, value: 20, required: true }], (v) => command({ command: 'show', ...v }), { label: 'Show now' });
  const remove = (d) => confirm(`Remove ${d.name}?`, 'It will have to be registered again.', 'Remove', () => del(`/admin/devices/${d.id}`)).then((ok) => ok && render());
  const common = [['Status', (d) => [state(d.status), ' ', d.status === 'approved' && (d.online ? tag('Online', 'good') : tag('Offline'))]], ['Address', (d) => d.ip || '–'], ['Last connected', (d) => when(d.last_seen_at)]];
  const actions = (d) => [d.status !== 'approved' && button('Approve', () => status(d, 'approved'), 'primary'), d.status !== 'revoked' && button('Block', () => status(d, 'revoked'), 'link'), button('Remove', () => remove(d), 'link')];
  page('Displays and computers', [button('Identify', () => command({ command: 'identify' })), button('Reload walls', () => command({ command: 'reload' })), button('Clear', () => command({ command: 'clear' })), button('Show text now', showText, 'primary')],
    panel('Video walls', h('p', { class: 'muted' }, 'On the screen’s computer, open ', h('a', { href: '/wall/', target: '_blank' }, `${location.origin}/wall/`), ' and approve the code it shows.'),
      table([['Name', (d) => h('b', {}, d.name)], ['Code', (d) => (d.status === 'pending' ? h('span', { class: 'code' }, d.pairing_code) : '–')], ['Layout', (d) => words(d.display.layout)], ...common, ['', (d) => [d.status === 'approved' && button('Configure', () => configure(d), 'link'), actions(d)]]], walls, 'No video walls registered yet.')),
    panel('Computers', table([['Name', (d) => h('b', {}, d.name)], ['Last user', (d) => d.last_user?.full_name || '–'], ...common, ['', actions]], others, 'Computers appear here when someone signs in with the desktop client.')));
}

async function moderation() {
  const [{ settings: s, languages }, rules, records] = await Promise.all([get('/admin/settings'), get('/admin/moderation/rules'), get('/admin/moderation/records?limit=200')]);
  const language = new Intl.DisplayNames([], { type: 'language' });
  const actions = [['mask', 'Mask'], ['remove', 'Remove'], ['replace', 'Replace with other text'], ['block', 'Block the message'], ['allow', 'Allow (exempt a built-in word)']];
  const rule = (r) => ask(r ? 'Edit rule' : 'Add rule', [{ name: 'term', label: 'Word or phrase', value: r?.term, required: true, minLength: 2, readOnly: !!r }, { name: 'action', label: 'Action', type: 'select', value: r?.action || 'mask', options: actions }, { name: 'replacement', label: 'Replacement text', value: r?.replacement, hint: 'For the Replace action.' }, { name: 'category', label: 'Category', value: r?.category || 'custom' }], (v) => post('/admin/moderation/rules', v)).then((ok) => ok && render());
  const fields = [{ name: 'moderation_enabled', label: 'Filter messages, requests, comments and announcements', type: 'check', value: s.moderation_enabled },
    { name: 'moderation_block_severe', label: 'Block text containing slurs, threats or abuse', type: 'check', value: s.moderation_block_severe, hint: 'Otherwise it is cleaned like the rest.' },
    { name: 'moderation_mode', label: 'Prohibited words are', type: 'select', value: s.moderation_mode, options: [['mask', 'Masked'], ['remove', 'Removed']] }, { name: 'moderation_replacement', label: 'Mask', value: s.moderation_replacement, required: true, maxLength: 40, hint: 'One character repeats for each letter; longer text is used once.' },
    { name: 'moderation_repeat_limit', label: 'Block after this many offences', type: 'number', min: 0, value: s.moderation_repeat_limit, required: true, hint: '0 never blocks for repetition.' }, { name: 'moderation_repeat_window_minutes', label: 'Counted over (minutes)', type: 'number', min: 1, value: s.moderation_repeat_window_minutes, required: true },
    { name: 'moderation_languages', label: 'Built-in word lists', type: 'picker', value: s.moderation_languages, options: languages.map((l) => [l, language.of(l)]) }];
  const result = h('div', { role: 'status' });
  const test = h('textarea', { 'aria-label': 'Text to test', placeholder: 'Type text to see what the filter does' });
  page('Message filtering', [button('Add rule', () => rule(), 'primary')],
    h('div', { class: 'columns', style: { marginBottom: '18px' } }, panel('Filtering rules', settingsForm(fields)),
      h('div', {}, h('div', { style: { marginBottom: '18px' } }, panel('Try the filter', test, h('div', { class: 'row', style: { margin: '8px 0' } }, button('Test', async () => {
        const r = await post('/admin/moderation/test', { text: test.value });
        result.replaceChildren(h('p', {}, r.blocked ? tag('Blocked', 'bad') : r.matches.length ? tag('Cleaned', 'warn') : tag('Unchanged', 'good')), h('pre', {}, r.blocked ? '' : r.text), h('p', { class: 'muted small' }, r.matches.map((m) => `${m.term} (${m.category})`).join(', ')));
      })), result)),
      panel('Organisation word list', table([['Word', (r) => h('b', {}, r.term)], ['Action', (r) => words(r.action) + (r.action === 'replace' ? `: ${r.replacement}` : '')], ['Category', (r) => r.category], ['', (r) => [button('Edit', () => rule(r), 'link'), button('Delete', () => del(`/admin/moderation/rules/${r.id}`).then(render), 'link')]]], rules, 'Only the built-in lists apply. Add words specific to your organisation.')))),
    panel('Moderation records', table([['When', (r) => when(r.created_at)], ['Employee', (r) => r.user?.full_name || '–'], ['Where', (r) => words(r.context)], ['Written', (r) => r.original, 'text'], ['Result', (r) => [tag(words(r.action), r.action === 'blocked' ? 'bad' : 'warn'), r.reason && ` ${r.reason}`, r.cleaned && h('div', { class: 'small' }, r.cleaned)], 'text'],
      ['', (r) => (r.reviewed ? h('span', { class: 'muted' }, 'Reviewed') : button('Mark reviewed', () => post(`/admin/moderation/records/${r.id}/review`).then(render)))]], records, 'Nothing has been filtered yet.')));
}

function settingsForm(fields) {
  const form = h('form', { onsubmit: async (e) => {
    e.preventDefault();
    try { await patch('/admin/settings', values(form, fields)); toast('Settings saved'); } catch (err) { toast(err.message); }
  } }, fields.map(field), h('button', { class: 'primary' }, 'Save settings'));
  return form;
}

async function settings() {
  const [data, tokens, users] = await Promise.all([get('/admin/settings'), get('/admin/tokens'), get('/users')]);
  const s = data.settings, c = data.server;
  const number = (name, label, hint, min = 0) => ({ name, label, hint, type: 'number', min, value: s[name], required: true });
  const grid = {};
  const permissions = h('form', { onsubmit: async (e) => {
    e.preventDefault();
    const pick = (role) => data.permissions.map((p) => p.name).filter((n) => grid[role + n].checked);
    try { await patch('/admin/settings', { permissions: { manager: pick('manager'), employee: pick('employee') } }); toast('Permissions saved'); } catch (err) { toast(err.message); }
  } }, table([['Permission', (p) => p.description], ...['employee', 'manager'].map((role) => [words(role), (p) => (grid[role + p.name] = h('input', { type: 'checkbox', checked: s.permissions[role].includes(p.name), 'aria-label': `${words(role)}: ${p.description}` }))])], data.permissions, ''),
  h('button', { class: 'primary', style: { marginTop: '12px' } }, 'Save permissions'));
  const token = () => {
    let made;
    return ask('Add integration token', [{ name: 'label', label: 'Application', required: true }, { name: 'user_id', label: 'Acts as', type: 'select', number: true, options: choices(users), hint: 'Use a separate account with only the role it needs.' }, { name: 'days', label: 'Valid for (days)', type: 'number', min: 1, value: 365, hint: 'Leave empty for no expiry.' }], async (v) => { made = await post('/admin/tokens', v); }, { label: 'Create token' })
      .then(async (ok) => { if (!ok) return; await render(); show('Integration token', h('p', {}, 'Copy it now. It will not be shown again.'), h('pre', { class: 'code', style: { fontSize: '14px' } }, made.token)); });
  };
  page('Settings', [], h('div', { class: 'columns' },
    panel('Organisation', settingsForm([{ name: 'organisation_name', label: 'Organisation name', value: s.organisation_name, required: true },
      { name: 'allow_self_registration', label: 'Employees can register themselves', type: 'check', value: s.allow_self_registration, hint: 'You approve each account.' },
      { name: 'require_device_approval', label: 'New computers need approval', type: 'check', value: s.require_device_approval, hint: 'Administrators are exempt.' },
      { name: 'wall_requests', label: 'Requests on video walls', type: 'select', value: s.wall_requests, options: [['off', 'None'], ['flagged', 'Only those marked for display'], ['department', 'Department requests and those marked for display'], ['all', 'All, including personal requests']], hint: 'Walls show the title, never the description.' },
      number('pending_reminder_minutes', 'Remind about unanswered requests after (minutes)', '0 turns reminders off.')])),
    panel('Retention and backup', settingsForm([number('retention_messages_days', 'Keep messages (days)', '0 keeps them for ever.'), number('retention_requests_days', 'Keep closed requests (days)', '0 keeps them for ever.'), number('retention_notifications_days', 'Keep notifications (days)'), number('retention_audit_days', 'Keep the audit log (days)'), number('retention_moderation_days', 'Keep moderation records (days)'), number('backup_interval_hours', 'Back up every (hours)', '0 turns automatic backup off.'), number('backup_keep', 'Backups to keep', null, 1)])),
    panel('Who can do what', permissions),
    h('div', {}, h('div', { style: { marginBottom: '18px' } }, panel('Server', table([['Setting', (r) => r[0]], ['Value', (r) => String(r[1]), 'text']], [['Name', c.name], ['Address', `${c.host}:${c.port}`], ['Encryption (TLS)', c.tls ? 'On' : 'Off'], ['Discovery', c.discovery ? `On, UDP port ${c.discovery_port}${c.mdns ? ' and mDNS' : ''}` : 'Off'], ['Database', c.database], ['Allowed networks', c.allowed_networks.join(', ') || 'Any']], ''), h('p', { class: 'muted small', style: { marginTop: '10px' } }, `Change these in ${c.config_file}, then restart the server.`))),
      panel('Integrations', table([['Application', (t) => h('b', {}, t.label)], ['Acts as', (t) => t.user.full_name], ['Expires', (t) => (t.expires_at ? when(t.expires_at) : 'Never')], ['', (t) => button('Revoke', () => del(`/admin/tokens/${t.id}`).then(render), 'link')]], tokens, 'No applications are connected.'), h('div', { style: { marginTop: '12px' } }, button('Add token', token))))));
}

async function records() {
  const filter = records.filter ||= { action: '' };
  const [rows, backups] = await Promise.all([get(`/admin/audit?limit=200&action=${encodeURIComponent(filter.action)}`), get('/admin/backups')]);
  const download = async (b) => {
    const r = await fetch(`/api/admin/backups/${b.name}`, { headers: { Authorization: `Bearer ${session.token}` } });
    if (!r.ok) throw new Error('The backup could not be downloaded.');
    const a = h('a', { href: URL.createObjectURL(await r.blob()), download: b.name });
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
  };
  page('Audit and backup', [h('select', { 'aria-label': 'Action', onchange: (e) => { filter.action = e.target.value; render(); } }, [['', 'All activity'], ['login', 'Sign-ins'], ['user', 'Employees'], ['device', 'Devices'], ['display', 'Displays'], ['settings', 'Settings'], ['moderation', 'Moderation'], ['announcement', 'Announcements'], ['backup', 'Backups']].map(([v, t]) => h('option', { value: v, selected: v === filter.action }, t))),
    button('Back up now', async () => { await post('/admin/backups'); toast('Backup created and checked'); render(); }, 'primary')],
  panel('Backups', table([['File', (b) => b.name], ['Size', (b) => `${Math.ceil(b.size / 1024).toLocaleString()} KB`], ['', (b) => button('Download', () => download(b), 'link')]], backups.slice(0, 5), 'No backups yet.'), h('p', { class: 'muted small', style: { marginTop: '10px' } }, 'To restore one, stop the server and run: corp restore <file>')),
  panel('Audit log', table([['When', (a) => when(a.created_at)], ['Who', (a) => a.actor], ['Action', (a) => a.action], ['Target', (a) => a.target || '–', 'text'], ['Address', (a) => a.ip || '–']], rows, 'Nothing recorded for this filter.')));
}

const PAGES = { overview: ['Overview', overview, 'live'], employees: ['Employees', employees, '', 'pending_employees'], organisation: ['Departments and teams', organisation], channels: ['Channels', channels], announcements: ['Announcements', announcements], requests: ['Requests', requests, 'live', 'overdue_requests'], devices: ['Displays and computers', devices, 'live', 'pending_devices'], moderation: ['Message filtering', moderation, '', 'moderation_unreviewed'], records: ['Audit and backup', records], settings: ['Settings', settings] };
const current = () => (location.hash.slice(1) in PAGES ? location.hash.slice(1) : 'overview');

// --- Shell -------------------------------------------------------------------
async function render() {
  if (!me) return;
  const name = current();
  try {
    counts = await get('/admin/overview');
    drawNav();
    await PAGES[name][1]();
  } catch (err) {
    if (me) main.replaceChildren(h('p', { class: 'error' }, err.message), button('Try again', render));
  }
}
function drawNav() {
  document.querySelector('nav').replaceChildren(h('div', { class: 'logo brand', role: 'img', 'aria-label': 'CORP' }), h('div', { class: 'org' }, me.organisation),
    ...Object.entries(PAGES).map(([key, [label, , , count]]) => h('a', { href: `#${key}`, 'aria-current': key === current() ? 'page' : null }, label, counts[count] > 0 && h('span', { class: 'count' }, counts[count]))),
    h('div', { class: 'foot' }, me.full_name, h('br'), button('Sign out', async () => { await post('/auth/logout').catch(() => {}); session.token = null; signIn(); })));
}
function live() {
  socket?.close();
  const ws = socket = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
  ws.onopen = () => { retry = 0; ws.send(JSON.stringify({ type: 'auth', token: session.token })); };
  ws.onmessage = (e) => {
    const { event, data } = JSON.parse(e.data);
    if (event === 'notification' && /^(device|user)\./.test(data.kind)) toast(`${data.title}: ${data.body}`);
    if (!['presence', 'request', 'notification', 'directory'].includes(event) || PAGES[current()][2] !== 'live') return;
    clearTimeout(refreshTimer);
    // Never redraw under an open dialog or while someone is typing.
    refreshTimer = setTimeout(() => { if (!document.querySelector('dialog') && !main.contains(document.activeElement)) render(); }, 800);
  };
  ws.onclose = () => { if (ws === socket && session.token) setTimeout(live, Math.min(30000, 1000 * 2 ** retry++)); };
}
async function start() {
  const user = await get('/me');
  if (user.must_change_password) return newPassword();
  if (user.role !== 'admin') { session.token = null; return signIn('This area is for administrators. Use the desktop client instead.'); }
  me = { ...user, organisation: (await get('/info')).organisation };
  main = h('main');
  app.replaceChildren(h('div', { class: 'shell' }, h('nav', { 'aria-label': 'Main' }), main));
  live();
  await render();
}
function entry(title, text, fields, label, submit, message = '') {
  me = null;
  const ws = socket; socket = null; ws?.close();
  const error = h('p', { class: 'error', role: 'alert' }, message);
  const form = h('form', { class: 'signin', onsubmit: async (e) => {
    e.preventDefault();
    try { await submit(values(form, fields)); } catch (err) { error.textContent = err.message; }
  } }, h('h1', { class: 'logo', role: 'img', 'aria-label': title }), h('p', { class: 'muted' }, text), fields.map(field), h('button', { class: 'primary' }, label), error);
  app.replaceChildren(form);
  form.elements[0].focus();
}
const signIn = (message) => entry('CORP', 'Administration', [{ name: 'username', label: 'Username', required: true, autocomplete: 'username' }, { name: 'password', label: 'Password', type: 'password', required: true, autocomplete: 'current-password' }], 'Sign in', async (v) => {
  session.token = (await post('/auth/login', { ...v, kind: 'web' })).token;
  await start();
}, message);
const newPassword = () => entry('CORP', 'Choose a new password to continue.', [{ name: 'current_password', label: 'Current password', type: 'password', required: true }, { name: 'new_password', label: 'New password', type: 'password', required: true, minLength: 8, autocomplete: 'new-password', hint: 'At least 8 characters.' }], 'Change password', async (v) => { await post('/me/password', v); await start(); });

session.onEnd = () => signIn('Your session has ended. Sign in again.');
addEventListener('hashchange', render);
if (session.token) start().catch(() => signIn()); else signIn();
