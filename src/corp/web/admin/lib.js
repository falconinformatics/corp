// Small helpers: API access, DOM building (text is always inserted as text, never HTML), forms.
const store = sessionStorage;
export const session = {
  get token() { return store.getItem('corp-token'); },
  set token(v) { v ? store.setItem('corp-token', v) : store.removeItem('corp-token'); },
  onEnd: () => {},
};

export async function api(method, path, body) {
  let response;
  try {
    response = await fetch('/api' + path, {
      method,
      headers: { ...(session.token && { Authorization: `Bearer ${session.token}` }), ...(body && { 'Content-Type': 'application/json' }) },
      body: body && JSON.stringify(body),
    });
  } catch { throw new Error('The server cannot be reached. Check the network and try again.'); }
  const data = await response.json().catch(() => null);
  if (response.ok) return data;
  const error = new Error(data?.error?.message || `Server error ${response.status}`);
  error.code = data?.error?.code;
  if (response.status === 401 && session.token) { session.token = null; session.onEnd(); }
  throw error;
}
export const get = (p) => api('GET', p);
export const post = (p, b = {}) => api('POST', p, b);
export const patch = (p, b) => api('PATCH', p, b);
export const del = (p) => api('DELETE', p);

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'class') el.className = v;
    else if (k === 'style') Object.assign(el.style, v);
    else if (k in el && k !== 'list') el[k] = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  el.append(...children.flat(9).filter((c) => c != null && c !== false).map((c) => (c instanceof Node ? c : String(c))));
  return el;
}

export function toast(text) {
  const el = h('div', {}, text);
  document.getElementById('toasts').append(el);
  setTimeout(() => el.remove(), 5000);
}
/** Wraps an action button so that failures are shown and double clicks ignored. */
export const act = (fn) => async (e) => {
  const button = e.currentTarget;
  button.disabled = true;
  try { await fn(); } catch (err) { toast(err.message); } finally { button.disabled = false; }
};
export const button = (label, fn, cls = '') => h('button', { type: 'button', class: cls, onclick: act(async () => fn()) }, label);
export const tag = (text, tone = '') => h('span', { class: `tag ${tone}` }, text);
export const when = (v) => (v ? new Date(v).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '–');
export const words = (s) => { const t = String(s).replaceAll('_', ' '); return t[0].toUpperCase() + t.slice(1); };

export function table(columns, rows, empty) {
  if (!rows.length) return h('p', { class: 'empty' }, empty);
  return h('div', { class: 'scroll' }, h('table', {},
    h('thead', {}, h('tr', {}, columns.map(([name]) => h('th', { scope: 'col' }, name)))),
    h('tbody', {}, rows.map((r) => h('tr', {}, columns.map(([name, cell, cls]) => h('td', { class: cls || (name ? '' : 'actions') }, cell(r))))))));
}

/** Field: {name, label, type, value, options, hint, required, ...attributes} */
export function field(f) {
  const { name, label, type = 'text', value, options, hint, half, ...rest } = f;
  if (type === 'check') return h('label', { class: 'check' }, h('input', { type: 'checkbox', name, checked: !!value }), h('span', {}, label, hint && h('small', { class: 'hint' }, ' ', hint)));
  if (type === 'picker') {
    return h('div', { style: { marginBottom: '12px' } }, h('b', {}, label), hint && h('div', { class: 'hint' }, hint), h('div', { class: 'picker', 'data-picker': name },
      options.length ? options.map(([v, text]) => h('label', { class: 'check' }, h('input', { type: 'checkbox', value: v, checked: (value || []).includes(v) }), text)) : h('span', { class: 'muted' }, 'None yet')));
  }
  let input;
  if (type === 'select') {
    input = h('select', { name, ...rest }, options.map(([v, text]) => h('option', { value: v ?? '', selected: (v ?? '') === (value ?? '') }, text)));
  } else if (type === 'textarea') input = h('textarea', { name, value: value ?? '', ...rest });
  else input = h('input', { name, type, value: value ?? '', ...rest });
  return h('label', { class: 'field' }, h('span', {}, label), input, hint && h('small', {}, hint));
}

export function values(form, fields) {
  const out = {};
  for (const f of fields) {
    if (f.type === 'picker') {
      out[f.name] = [...form.querySelectorAll(`[data-picker="${f.name}"] input:checked`)].map((i) => (typeof f.options[0][0] === 'number' ? +i.value : i.value));
      continue;
    }
    const input = form.elements[f.name];
    if (f.type === 'check') out[f.name] = input.checked;
    else if (f.type === 'number' || f.number) out[f.name] = input.value === '' ? null : Number(input.value);
    else if (f.type === 'datetime-local') out[f.name] = input.value ? new Date(input.value).toISOString() : null;
    else out[f.name] = input.value;
  }
  return out;
}

export function ask(title, fields, submit, { label = 'Save', danger = false, intro } = {}) {
  return new Promise((resolve) => {
    const error = h('p', { class: 'error', role: 'alert' });
    const go = h('button', { class: danger ? 'danger' : 'primary' }, label);
    const form = h('form', { onsubmit: async (e) => {
      e.preventDefault();
      go.disabled = true; error.textContent = '';
      try { await submit(values(form, fields)); dialog.close('ok'); } catch (err) { error.textContent = err.message; } finally { go.disabled = false; }
    } }, h('h2', {}, title), intro && h('p', {}, intro), fields.map(field), error,
    h('div', { class: 'buttons' }, h('button', { type: 'button', onclick: () => dialog.close() }, 'Cancel'), go));
    const dialog = h('dialog', { onclose: () => { dialog.remove(); resolve(dialog.returnValue === 'ok'); } }, form);
    document.body.append(dialog);
    dialog.showModal();
  });
}
export const confirm = (title, intro, label, fn) => ask(title, [], fn, { label, danger: true, intro });
export function show(title, ...content) {
  const dialog = h('dialog', { onclose: () => dialog.remove() }, h('h2', {}, title), content, h('div', { class: 'buttons' }, h('button', { onclick: () => dialog.close() }, 'Close')));
  document.body.append(dialog);
  dialog.showModal();
  return dialog;
}
