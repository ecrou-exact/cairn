import { api } from '../core/api.js';

const folder = document.getElementById('folder');
const browse = document.querySelector('[data-browse-folder]');
const dialog = document.getElementById('import-folder-picker');
const home = dialog.querySelector('[data-home]');
const up = dialog.querySelector('[data-up]');
const drives = dialog.querySelector('[data-drives]');
const current = dialog.querySelector('[data-current-folder]');
const status = dialog.querySelector('[data-folder-status]');
const subfolders = dialog.querySelector('[data-subfolders]');
const use = dialog.querySelector('[data-use-folder]');
let listing = null;
let pending;

function destination(name, path) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'btn btn-sm btn-outline-secondary';
  button.textContent = name;
  button.addEventListener('click', () => load(path, true));
  return button;
}

async function load(path = '', focus = false) {
  pending?.abort();
  pending = new AbortController();
  const { signal } = pending;
  use.disabled = true;
  status.textContent = 'Loading folders…';
  try {
    const data = await api(`/folders?${new URLSearchParams({ path })}`, { signal });
    if (signal.aborted || !dialog.open) return;
    listing = data;
    up.disabled = data.parent === null;
    current.textContent = data.path;
    drives.replaceChildren(...data.drives.map((drive) => destination(drive, drive)));
    subfolders.replaceChildren(...data.folders.map(({ name, path }) => {
      const item = document.createElement('li');
      item.append(destination(name, path));
      return item;
    }));
    subfolders.scrollTop = 0;
    status.textContent = data.folders.length ? '' : 'No subfolders.';
    if (focus) current.focus();
  } catch (error) {
    if (signal.aborted || !dialog.open) return;
    status.textContent = error.message;
  }
  if (listing) {
    use.disabled = listing.path.length > folder.maxLength;
    if (use.disabled) status.textContent = 'This folder path is too long to use.';
  }
}

browse.addEventListener('click', () => {
  listing = null;
  up.disabled = true;
  current.textContent = '';
  drives.replaceChildren();
  subfolders.replaceChildren();
  dialog.showModal();
  load(folder.value.trim());
});
home.addEventListener('click', () => load('', true));
up.addEventListener('click', () => load(listing.parent, true));
use.addEventListener('click', () => {
  folder.value = listing.path;
  dialog.close();
});
dialog.querySelector('[data-cancel]').addEventListener('click', () => dialog.close());
dialog.addEventListener('close', () => {
  if (!dialog.open) pending?.abort();
});
browse.hidden = false;
