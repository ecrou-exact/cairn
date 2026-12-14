import { api } from '../core/api.js';

const number = new Intl.NumberFormat();

function metric(card, name, value) {
  const node = card.querySelector(`[data-ai-${name}]`);
  if (!node) return;
  node.textContent = value;
  node.hidden = !value;
}

function updateCard(card, usage) {
  metric(card, 'model', usage.model);
  metric(card, 'context', usage.window ? `${number.format(usage.context_tokens)} / ${number.format(usage.window)} context` : '');
  metric(card, 'total', usage.total_tokens ? `${number.format(usage.total_tokens)} tokens total` : '');
  const gauge = card.querySelector('[data-gauge]');
  if (!gauge || !usage.window) return;
  const percent = Math.min(usage.percent, 100);
  gauge.setAttribute('aria-label', `${percent}% of the context window used`);
  gauge.classList.toggle('is-high', percent >= 80);
  gauge.classList.toggle('is-mid', percent >= 50 && percent < 80);
  gauge.querySelector('[data-gauge-fill]').setAttribute('stroke-dasharray', `${percent.toFixed(1)} 100`);
  const value = gauge.querySelector('[data-gauge-value]');
  if (value.firstChild) value.firstChild.textContent = String(Math.floor(percent));
}

function updateLimits(windows) {
  const node = document.querySelector('[data-ai-codex-limits]');
  if (!node) return;
  const badges = windows.map(({ label, left }) => {
    const badge = document.createElement('span');
    badge.className = 'cn-badge cn-badge-neutral';
    badge.textContent = `${label} · ${left}% left`;
    return badge;
  });
  node.replaceChildren('Codex ', ...badges.flatMap((badge) => [badge, ' ']));
  node.hidden = !badges.length;
  node.parentElement.hidden = node.hidden && !node.previousElementSibling.matches('p');
}

let loading = false;
async function refresh() {
  if (document.hidden || loading) return;
  loading = true;
  try {
    const [tracked, activity] = await Promise.all([
      api(`/agents/sessions${location.search}`),
      api('/agents/activity'),
    ]);
    const sessions = new Map(tracked.sessions.map((session) => [session.id, session]));
    for (const card of document.querySelectorAll('[data-ai-session]')) {
      const session = sessions.get(card.dataset.aiSession);
      if (session) updateCard(card, session.usage);
    }
    const external = new Map([...activity.outside, ...activity.saved].map((session) => [session.key, session]));
    const cards = [...document.querySelectorAll('[data-ai-external]')];
    const changed = cards.length !== external.size || cards.some((card) => {
      const item = external.get(card.dataset.aiExternal);
      return !item || item.running !== card.classList.contains('is-running')
        || String(Boolean(item.can_view)) !== card.dataset.aiCanView
        || String(Boolean(item.can_stop)) !== card.dataset.aiCanStop
        || String(Boolean(item.can_move)) !== card.dataset.aiCanMove;
    });
    document.getElementById('ai-outside-changed').hidden = !changed;
    for (const card of cards) {
      const item = external.get(card.dataset.aiExternal);
      if (item) updateCard(card, item.usage);
    }
    updateLimits(activity.codex_limits);
  } catch {
    // The existing information stays visible until Cairn answers again.
  } finally {
    loading = false;
  }
}

setInterval(refresh, 8000);
