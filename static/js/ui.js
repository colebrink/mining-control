// Toasts, confirm/prompt modals and the settings drawer.
import { $, h, clear } from './dom.js';

// ------------------------------------------------------------------ toasts
const toastsEl = () => $('#toasts');

export function toast({ kind = 'info', title = '', message = '', action = null, timeout = 5000 } = {}) {
  const root = toastsEl();
  if (!root) return () => {};
  let closed = false;
  const el = h('div.toast', { dataset: { kind }, role: 'status' });
  const text = h('div.toast-text', null,
    title ? h('span.toast-title', null, title) : null,
    message ? h('span.toast-msg', null, message) : null);
  el.appendChild(text);
  const close = () => {
    if (closed) return;
    closed = true;
    el.classList.add('leaving');
    setTimeout(() => el.remove(), 200);
  };
  if (action) {
    el.appendChild(h('button.btn.btn-sm', {
      class: `btn btn-sm ${action.kind === 'amber' ? 'btn-amber' : action.kind === 'danger' ? 'btn-danger' : ''}`,
      onClick: () => { close(); action.onClick?.(); },
    }, action.label));
  }
  el.appendChild(h('button.toast-x', { 'aria-label': 'Dismiss', onClick: close }, '×'));
  root.appendChild(el);
  while (root.children.length > 5) root.firstElementChild.remove();
  if (timeout > 0) setTimeout(close, timeout);
  return close;
}

export function toastError(e, title = 'Request failed') {
  toast({ kind: 'error', title, message: e?.message || String(e), timeout: 7000 });
}

// ------------------------------------------------------------------ modal
let modalOpen = null;

function closeModal(result) {
  if (!modalOpen) return;
  const { root, resolve, keyHandler } = modalOpen;
  modalOpen = null;
  document.removeEventListener('keydown', keyHandler);
  root.remove();
  resolve(result);
}

/**
 * confirm({ title, body, buttons:[{label, value, kind, primary}], danger })
 * body: string | Node | Node[]
 * Resolves with the chosen button's value, or null when dismissed.
 */
export function confirm({ title, body, buttons, cancelLabel = 'Cancel' }) {
  if (modalOpen) closeModal(null);
  const btns = buttons || [{ label: 'OK', value: true, kind: 'primary' }];
  return new Promise((resolve) => {
    const bodyEl = h('div.modal-body');
    if (typeof body === 'string') bodyEl.appendChild(h('p', null, body));
    else if (body) (Array.isArray(body) ? body : [body]).forEach((n) => bodyEl.appendChild(n));

    const actions = h('div.modal-actions');
    actions.appendChild(h('button.btn.btn-ghost', { type: 'button', onClick: () => closeModal(null) }, cancelLabel));
    let primaryBtn = null;
    for (const b of btns) {
      const cls = b.kind === 'primary' ? 'btn btn-primary' : b.kind === 'danger' ? 'btn btn-danger' : b.kind === 'amber' ? 'btn btn-amber' : 'btn';
      const el = h('button', { class: cls, type: 'button', onClick: () => closeModal(b.value) }, b.label);
      if (b.primary || b.kind === 'primary' || b.kind === 'danger') primaryBtn = primaryBtn || el;
      actions.appendChild(el);
    }
    const modal = h('div.modal', { role: 'dialog', 'aria-modal': 'true' }, h('h2', null, title), bodyEl, actions);
    const root = h('div.modal-backdrop', { onClick: (e) => { if (e.target === root) closeModal(null); } }, modal);
    const keyHandler = (e) => {
      if (e.key === 'Escape') { e.preventDefault(); closeModal(null); }
      if (e.key === 'Enter' && !(e.target instanceof HTMLTextAreaElement)) {
        const focused = document.activeElement;
        if (focused && focused.tagName === 'BUTTON' && modal.contains(focused)) return;
        if (primaryBtn) { e.preventDefault(); primaryBtn.click(); }
      }
    };
    document.addEventListener('keydown', keyHandler);
    $('#modal-root').appendChild(root);
    modalOpen = { root, resolve, keyHandler };
    const firstInput = modal.querySelector('input,select,textarea');
    (firstInput || primaryBtn || actions.firstElementChild).focus();
  });
}

/** Text prompt. Resolves with the trimmed string or null. */
export function promptText({ title, label, value = '', placeholder = '', okLabel = 'Save', validate }) {
  const input = h('input.input', { type: 'text', value, placeholder, maxlength: 40, spellcheck: false });
  const err = h('p', { style: { color: 'var(--red)', fontSize: '12px', minHeight: '16px' } });
  const body = [label ? h('p', null, label) : null, input, err];
  return new Promise((resolve) => {
    confirm({
      title,
      body,
      buttons: [{ label: okLabel, value: '__ok__', kind: 'primary' }],
    }).then((r) => {
      if (r !== '__ok__') return resolve(null);
      const v = input.value.trim();
      resolve(v || null);
    });
    if (validate) {
      input.addEventListener('input', () => { err.textContent = validate(input.value.trim()) || ''; });
    }
  });
}

// ------------------------------------------------------------------ drawer
export function openDrawer() {
  const d = $('#drawer');
  d.classList.add('open');
  d.setAttribute('aria-hidden', 'false');
  $('#scrim').classList.add('on');
  document.dispatchEvent(new CustomEvent('drawer:open'));
}

export function closeDrawer() {
  const d = $('#drawer');
  d.classList.remove('open');
  d.setAttribute('aria-hidden', 'true');
  $('#scrim').classList.remove('on');
  document.dispatchEvent(new CustomEvent('drawer:close'));
}

export function isDrawerOpen() {
  return $('#drawer').classList.contains('open');
}

export function initUi() {
  $('#scrim').addEventListener('click', closeDrawer);
  $('#drawer-close').addEventListener('click', closeDrawer);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !modalOpen && isDrawerOpen()) closeDrawer();
  });
}

/** Runs an async action while showing a busy state on a button. */
export async function busy(btn, fn) {
  if (btn) { btn.classList.add('busy'); btn.disabled = true; }
  try {
    return await fn();
  } finally {
    if (btn) { btn.classList.remove('busy'); btn.disabled = false; }
  }
}

export function listNode(items) {
  const ul = h('ul');
  for (const it of items) ul.appendChild(typeof it === 'string' ? h('li', null, it) : h('li', null, it));
  return ul;
}

export { clear };
