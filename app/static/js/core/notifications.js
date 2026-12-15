import { api } from './api.js';
import { onConnectionState, subscribe } from './events.js';

const menu = document.querySelector('[data-notifications]');
const summary = menu.querySelector('summary');
const badge = menu.querySelector('.cn-notifications-count');
const list = menu.querySelector('.cn-notifications-list');
const empty = menu.querySelector('[data-notifications-empty]');
const desktop = menu.querySelector('[data-notifications-desktop]');
const toast = document.querySelector('[data-notification-toast]');
const toastLink = toast.querySelector('a');
const status = document.querySelector('[data-notification-status]');
const readKey = 'cairn.notifications.read';
const shownKey = 'cairn.notifications.desktop-shown';
const limit = 30;
const recent = new Map();
const read = new Set(stored(readKey));
let hideTimer;

function stored(key) {
  try {
    const saved = JSON.parse(localStorage.getItem(key));
    return Array.isArray(saved) ? saved : [];
  } catch {
    return [];
  }
}

function remember(key, ids) {
  const saved = [...new Set([...stored(key), ...ids])].sort((a, b) => b - a).slice(0, 2 * limit);
  try {
    localStorage.setItem(key, JSON.stringify(saved));
  } catch {
    // The bell still works in this tab when browser storage is unavailable.
  }
}

function merge(events) {
  let changed = false;
  for (const { id, payload } of events) {
    if (recent.has(id)) continue;
    recent.set(id, payload);
    changed = true;
  }
  if (!changed) return false;
  const ordered = [...recent.keys()].sort((a, b) => b - a);
  for (const id of ordered.slice(limit)) recent.delete(id);
  return true;
}

function renderBadge() {
  const unread = [...recent.keys()].filter((id) => !read.has(id)).length;
  badge.hidden = !unread;
  badge.textContent = unread;
  summary.setAttribute('aria-label', unread ? `Notifications (${unread} unread)` : 'Notifications');
}

function render() {
  renderBadge();
  empty.hidden = recent.size > 0;
  const focused = list.contains(document.activeElement) ? document.activeElement.dataset.id : null;
  const rows = [...recent.entries()].sort(([a], [b]) => b - a);
  list.replaceChildren(...rows.map(([id, item]) => {
    const row = document.createElement('li');
    const link = document.createElement('a');
    const title = document.createElement('strong');
    const body = document.createElement('span');
    link.className = 'cn-menu-item';
    link.href = item.url;
    link.dataset.id = id;
    title.textContent = item.title;
    body.textContent = item.body;
    link.append(title, body);
    row.append(link);
    return row;
  }));
  if (focused) list.querySelector(`a[data-id="${focused}"]`)?.focus();
}

function markRead() {
  for (const id of recent.keys()) read.add(id);
  remember(readKey, recent.keys());
  renderBadge();
}

async function load() {
  try {
    const { notifications } = await api('/notifications');
    empty.textContent = 'No recent notifications.';
    if (merge(notifications)) {
      render();
      if (menu.open) markRead();
    }
  } catch {
    empty.textContent = 'Could not load notifications.';
  }
}

function canNotify() {
  return window.isSecureContext && 'Notification' in window;
}

function showDesktop(id, item) {
  if (!canNotify() || Notification.permission !== 'granted') return;
  const show = () => {
    if (stored(shownKey).includes(id)) return;
    try {
      const notice = new Notification(item.title, { body: item.body, tag: `cairn-${id}` });
      remember(shownKey, [id]);
      notice.onclick = () => {
        window.focus();
        location.assign(item.url);
        notice.close();
      };
    } catch {
      // Some browsers support permission prompts but require a service worker to display alerts.
    }
  };
  if (navigator.locks) navigator.locks.request(shownKey, show).catch(() => {});
  else show();
}

function receive(event) {
  const { id, payload: item } = event;
  if (!merge([event])) return;
  render();
  if (menu.open) markRead();
  status.textContent = `${item.title}. ${item.body}`;
  if (!document.hasFocus()) {
    showDesktop(id, item);
  } else if (!menu.open) {
    toastLink.href = item.url;
    toastLink.textContent = status.textContent;
    toast.hidden = false;
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => {
      if (!toast.matches(':focus-within, :hover')) toast.hidden = true;
    }, 8000);
  }
}

desktop.hidden = !canNotify() || Notification.permission !== 'default';
desktop.addEventListener('click', async () => {
  try {
    desktop.hidden = await Notification.requestPermission() !== 'default';
    if (desktop.hidden) summary.focus();
  } catch {
    desktop.hidden = true;
    summary.focus();
  }
});
toast.querySelector('button').addEventListener('click', () => {
  toast.hidden = true;
  summary.focus();
});
menu.addEventListener('toggle', () => {
  if (!menu.open) return;
  toast.hidden = true;
  markRead();
});
window.addEventListener('storage', (event) => {
  if (event.key !== readKey) return;
  for (const id of stored(readKey)) read.add(id);
  renderBadge();
});

subscribe('notification', receive);
onConnectionState((state) => {
  if (state === 'live') load();
});
load();
