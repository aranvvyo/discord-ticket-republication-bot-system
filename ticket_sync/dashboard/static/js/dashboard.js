/* Discord Ticket Sync — Admin Panel (vanilla JS, no external libraries) */
(() => {
  'use strict';

  const csrfMeta = document.querySelector('meta[name="csrf-token"]');
  const csrf = csrfMeta ? csrfMeta.content : '';
  const page = document.body.dataset.page || '';
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const el = (id) => document.getElementById(id);

  /* ------------------------------------------------------------------ helpers */
  function esc(value) {
    return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }

  function fmtTime(iso) {
    if (!iso) return '—';
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return String(iso);
    return date.toLocaleString(undefined, { month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit' });
  }

  function toast(message, kind = 'info') {
    const stack = el('toastStack');
    if (!stack) return;
    const node = document.createElement('div');
    node.className = `toast ${kind}`;
    node.textContent = message;
    stack.appendChild(node);
    setTimeout(() => { node.style.opacity = '0'; node.style.transition = 'opacity .3s'; }, 4200);
    setTimeout(() => node.remove(), 4600);
  }

  async function api(path, options = {}) {
    const opts = Object.assign({}, options, { headers: Object.assign({}, options.headers || {}) });
    const method = (opts.method || 'GET').toUpperCase();
    if (opts.body !== undefined && opts.body !== null && !(opts.body instanceof FormData)) {
      opts.headers['Content-Type'] = 'application/json';
      if (typeof opts.body !== 'string') opts.body = JSON.stringify(opts.body);
    }
    if (method !== 'GET') opts.headers['X-CSRF-Token'] = csrf;
    const response = await fetch(path, opts);
    if (response.status === 401) {
      window.location.href = '/login';
      throw new Error('Authentication required');
    }
    let data = null;
    try { data = await response.json(); } catch (err) { data = null; }
    if (!response.ok) {
      const message = (data && (data.error || data.message)) || `Request failed (${response.status})`;
      throw new Error(message);
    }
    return data;
  }

  function badge(text, kind = 'muted') {
    return `<span class="badge badge-${kind}">${esc(text)}</span>`;
  }

  const STATE_KINDS = {
    active: 'green', synced: 'green', executed: 'green', ok: 'green', connected: 'green', resolved: 'green',
    paused: 'amber', pending: 'amber', skipped: 'amber', deleted: 'muted', removed: 'muted',
    failed: 'red', dead: 'red', error: 'red', disconnected: 'red', deleted_source: 'amber', deleted_dest: 'amber',
  };
  const stateKind = (state) => STATE_KINDS[String(state || '').toLowerCase()] || 'blue';
  const stateBadge = (state) => badge(String(state || 'unknown').replace(/_/g, ' '), stateKind(state));

  function eventLabel(type) {
    return String(type || '').replace(/_/g, ' ');
  }

  function setChip(connected, username, dashboardOnly) {
    const chip = el('botChip');
    const text = el('botChipText');
    if (!chip || !text) return;
    chip.classList.remove('ok', 'bad', 'warn');
    if (dashboardOnly) {
      chip.classList.add('warn');
      text.textContent = 'Dashboard only';
    } else if (connected) {
      chip.classList.add('ok');
      text.textContent = username ? `Bot online · ${username}` : 'Bot online';
    } else {
      chip.classList.add('bad');
      text.textContent = 'Bot offline';
    }
  }

  async function loadChip() {
    try {
      const data = await api('/api/overview');
      setChip(data.bot.connected, data.bot.username, data.bot.dashboard_only);
    } catch (err) { /* the page content reports errors itself */ }
  }

  /* ------------------------------------------------------------------ navigation */
  function initNav() {
    const sidebar = el('sidebar');
    const overlay = el('sidebarOverlay');
    const close = () => { sidebar && sidebar.classList.remove('open'); overlay && overlay.classList.remove('show'); };
    const toggle = () => {
      if (!sidebar || !overlay) return;
      sidebar.classList.toggle('open');
      overlay.classList.toggle('show');
    };
    const button = el('menuBtn');
    if (button) button.addEventListener('click', toggle);
    if (overlay) overlay.addEventListener('click', close);
    $$('.nav a').forEach((link) => link.addEventListener('click', close));
  }

  /* ------------------------------------------------------------------ modal */
  const backdrop = el('modalBackdrop');
  function closeModal() {
    if (!backdrop) return;
    backdrop.hidden = true;
    backdrop.innerHTML = '';
  }
  function openModal({ title, body, actions = [] }) {
    if (!backdrop) return null;
    backdrop.innerHTML = '';
    const modal = document.createElement('div');
    modal.className = 'modal';
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    const head = document.createElement('div');
    head.className = 'modal-head';
    head.innerHTML = `<h3>${esc(title)}</h3>`;
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'modal-close';
    closeBtn.setAttribute('aria-label', 'Close');
    closeBtn.textContent = '×';
    closeBtn.addEventListener('click', closeModal);
    head.appendChild(closeBtn);
    const bodyNode = document.createElement('div');
    bodyNode.className = 'modal-body';
    if (body instanceof Node) bodyNode.appendChild(body);
    else bodyNode.innerHTML = body || '';
    const foot = document.createElement('div');
    foot.className = 'modal-foot';
    actions.forEach((action) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = `btn ${action.className || 'btn-ghost'}`;
      btn.textContent = action.label;
      btn.addEventListener('click', async () => {
        try {
          const keep = await action.onClick(btn);
          if (keep !== false) closeModal();
        } catch (err) {
          toast(err.message || 'Action failed', 'error');
        }
      });
      foot.appendChild(btn);
    });
    modal.append(head, bodyNode, foot);
    backdrop.appendChild(modal);
    backdrop.hidden = false;
    const firstInput = modal.querySelector('input, textarea, select');
    if (firstInput) setTimeout(() => firstInput.focus(), 30);
    return modal;
  }
  if (backdrop) {
    backdrop.addEventListener('click', (event) => { if (event.target === backdrop) closeModal(); });
    document.addEventListener('keydown', (event) => { if (event.key === 'Escape' && !backdrop.hidden) closeModal(); });
  }

  function confirmModal(title, message, confirmLabel, onConfirm) {
    openModal({
      title,
      body: `<p class="pre-line">${esc(message)}</p>`,
      actions: [
        { label: 'Cancel', className: 'btn-ghost' },
        { label: confirmLabel, className: 'btn-danger', onClick: onConfirm },
      ],
    });
  }

  /* ================================================================== OVERVIEW */
  async function initOverview() {
    async function load() {
      try {
        const data = await api('/api/overview');
        render(data);
      } catch (err) {
        toast(err.message, 'error');
      }
    }
    function render(data) {
      setChip(data.bot.connected, data.bot.username, data.bot.dashboard_only);
      const s = data.stats;
      const cards = [
        ['Bot status', data.bot.connected ? 'Connected' : 'Disconnected',
          data.bot.username || (data.bot.dashboard_only ? 'Dashboard-only mode' : 'No active bot session'),
          data.bot.connected ? 'green' : 'amber'],
        ['Source server', (data.source && data.source.guild_name) || 'Not checked',
          `Category: ${(data.source && data.source.category_name) || '—'}`, data.source && data.source.connected ? 'green' : 'amber'],
        ['Destination server', (data.destination && data.destination.guild_name) || 'Not checked',
          `Category: ${(data.destination && data.destination.category_name) || '—'}`, data.destination && data.destination.connected ? 'green' : 'amber'],
        ['Active synchronized tickets', s.active_tickets, `${s.total_replicated} total replicated`, ''],
        ['Total replicated channels', s.total_replicated, 'Active and closed tickets', ''],
        ['Total synchronized messages', s.synchronized_messages, 'Synced message records', ''],
        ['Active triggers', s.active_triggers, 'Enabled keyword triggers', ''],
        ['Failed synchronizations', s.failed_syncs, `${s.pending_retries} waiting in the retry queue`, s.failed_syncs ? 'amber' : ''],
        ['Duplicate messages prevented', s.duplicates_prevented, 'Blocked by unique IDs and event guards', ''],
      ];
      let html = cards.map(([label, value, sub, cls]) => (
        `<div class="stat ${cls}"><div class="label">${esc(label)}</div>` +
        `<div class="value">${esc(value)}</div><div class="sub">${esc(sub)}</div></div>`
      )).join('');
      html += `<div class="stat"><div class="label">Last activity</div>` +
        `<div class="value" style="font-size:17px;line-height:1.4;margin-top:8px;">${esc(fmtTime(s.last_activity))}</div>` +
        `<div class="sub">Last successful sync: ${esc(fmtTime(s.last_successful_sync_at))}</div></div>` +
        `<div class="stat"><div class="label">Open errors</div><div class="value">${esc(s.unresolved_errors)}</div>` +
        `<div class="sub"><a href="/errors">Open error logs</a></div></div>`;
      el('statGrid').innerHTML = html;
      const image = el('statsImage');
      if (image) image.src = data.stats_image;

      const serverCard = (title, info, ids) => {
        const connected = info && info.connected;
        return `<div class="list-item"><div class="grow">` +
          `<div class="row"><strong>${esc(title)}</strong>${connected ? badge('connected', 'green') : badge('not verified', 'amber')}</div>` +
          `<div class="meta">Server: ${esc((info && info.guild_name) || '—')} · Guild ID <code>${esc((info && info.guild_id) || ids.guild_id)}</code></div>` +
          `<div class="meta">Category: ${esc((info && info.category_name) || '—')} · Category ID <code>${esc((info && info.category_id) || ids.category_id)}</code></div>` +
          `</div></div>`;
      };
      el('serverCards').innerHTML =
        serverCard('Source server', data.source, data.server_ids.source) +
        serverCard('Destination server', data.destination, data.server_ids.destination);

      el('recentLogs').innerHTML = data.recent_logs.length
        ? data.recent_logs.map((log) => `<div class="list-item"><div class="grow">` +
            `<div class="row">${badge(eventLabel(log.event_type), 'blue')}<span class="meta">${esc(fmtTime(log.created_at))}</span></div>` +
            `<div class="text">${esc(log.message)}</div></div></div>`).join('')
        : '<p class="empty">No activity recorded yet.</p>';

      el('recentErrors').innerHTML = data.recent_errors.length
        ? data.recent_errors.map((item) => `<div class="list-item"><div class="grow">` +
            `<div class="row">${badge(item.category, 'red')}<span class="meta">${esc(fmtTime(item.created_at))}</span></div>` +
            `<div class="text">${esc(item.message)}</div></div></div>`).join('')
        : '<p class="empty">No open errors. Everything is running cleanly.</p>';
    }
    await load();
    const testBtn = el('testTicketBtn');
    if (testBtn) {
      testBtn.addEventListener('click', async () => {
        const label = testBtn.textContent;
        testBtn.disabled = true;
        testBtn.textContent = 'Testing…';
        try {
          const data = await api('/api/test-ticket', { method: 'POST', body: {} });
          toast(data.message, 'success');
        } catch (err) {
          toast(err.message, 'error');
        }
        testBtn.disabled = false;
        testBtn.textContent = label;
        load();
      });
    }
    setInterval(() => { if (!document.hidden) load(); }, 10000);
  }

  /* ================================================================== AUTHENTICATION */
  function permissionTable(side) {
    const perms = (side.permissions || []).map((perm) => (
      `<div class="perm" title="${esc(perm.detail || '')}">` +
      `<span class="dot ${perm.ok ? 'green' : 'red'}"></span>` +
      `<span>${esc(perm.label || perm.name)}</span>` +
      `<span class="spacer"></span>${perm.ok ? '✓' : '✗'}</div>`
    )).join('');
    return `<div class="stack"><div class="row" style="justify-content:space-between;">` +
      `<h3 style="font-size:15px;">${side.role === 'source' ? 'Source server' : 'Destination server'} ` +
      `— ${esc(side.guild_name || 'not found')}</h3>${side.connected ? badge('connected', 'green') : badge('not connected', 'red')}</div>` +
      `<div class="cell-sub">Guild <code>${esc(side.guild_id)}</code> · Category ${esc(side.category_name || 'not found')} <code>${esc(side.category_id)}</code></div>` +
      (side.error ? `<div class="notice danger">${esc(side.error)}</div>` : '') +
      `<div class="perm-grid">${perms}</div></div>`;
  }

  async function initAuthentication() {
    async function load() {
      try {
        const data = await api('/api/auth/status');
        render(data);
      } catch (err) { toast(err.message, 'error'); }
    }
    function render(data) {
      const bot = data.bot;
      const missing = [...(data.source.missing_permissions || []), ...(data.destination.missing_permissions || [])];
      const botHtml = `<div class="grid-2">` +
        `<div class="stack">` +
          `<div class="row"><span class="chip ${bot.connected ? 'ok' : 'bad'}"><span class="dot"></span>${bot.connected ? 'Bot connected' : 'Bot disconnected'}</span>` +
          (bot.dashboard_only ? badge('dashboard-only mode', 'amber') : '') + `</div>` +
          `<dl class="kv">` +
            `<dt>Bot username</dt><dd>${esc(bot.username || '—')}</dd>` +
            `<dt>Bot ID</dt><dd><code>${esc(bot.user_id || '—')}</code></dd>` +
            `<dt>Session ID</dt><dd>${esc(bot.session_id || '—')}</dd>` +
            `<dt>Last session status</dt><dd>${esc(bot.last_session_status || '—')}</dd>` +
            `<dt>Last successful sync</dt><dd>${esc(fmtTime(data.last_successful_sync_at))}</dd>` +
            `<dt>Required permissions</dt><dd>${esc((data.required_permissions || []).join(', '))}</dd>` +
          `</dl>` +
          (missing.length
            ? `<div class="notice danger">Missing permissions: ${esc([...new Set(missing)].join(', '))}. Grant them to the bot role in that server.</div>`
            : (bot.connected ? `<div class="notice">All required permissions are present in both servers.</div>` : '')) +
        `</div>` +
        `<div><img class="hero-image" src="${esc(data.status_image)}" alt="Bot status graphic"></div>` +
        `</div>`;
      el('authStatus').innerHTML = botHtml;
      el('permissionGrid').innerHTML = permissionTable(data.source) + permissionTable(data.destination);
    }
    await load();
    const button = el('recheckBtn');
    if (button) {
      button.addEventListener('click', async () => {
        button.disabled = true;
        try {
          const data = await api('/api/auth/recheck', { method: 'POST', body: {} });
          render(data);
          toast('Server status refreshed.', 'success');
        } catch (err) { toast(err.message, 'error'); }
        button.disabled = false;
      });
    }
  }

  /* ================================================================== SERVERS */
  async function initServers() {
    const fields = ['source_guild_id', 'source_category_id', 'dest_guild_id', 'dest_category_id',
      'owner_user_id', 'owner_display_name', 'default_ticket_name'];
    function render(data) {
      fields.forEach((key) => {
        const input = el(key);
        if (input) input.value = data[key] ?? '';
        const envHint = el(`env_${key}`);
        if (envHint && data.env) envHint.textContent = `From .env: ${data.env[key] ?? ''}`;
      });
      const mismatch = el('serverMismatch');
      if (mismatch) {
        mismatch.innerHTML = (data.mismatches && data.mismatches.length)
          ? `<div class="notice warn">Database values differ from .env for: ${esc(data.mismatches.join(', '))}. The database value is used.</div>`
          : '';
      }
      const card = (title, info, guildKey, catKey, prefix) => {
        const ok = info && info.connected;
        return `<div class="row"><strong>${esc(title)}</strong>${ok ? badge('connected', 'green') : badge('not verified', 'amber')}</div>` +
          `<div class="cell-sub">Server: ${esc((info && info.guild_name) || '—')} <code>${esc((info && info.guild_id) || data[guildKey])}</code></div>` +
          `<div class="cell-sub">Category: ${esc((info && info.category_name) || '—')} <code>${esc((info && info.category_id) || data[catKey])}</code></div>` +
          `<div class="cell-sub">The bot creates tickets inside this ${prefix} category.</div>`;
      };
      el('sourceStatus').innerHTML = card('Source server', data.source, 'source_guild_id', 'source_category_id', 'source');
      el('destStatus').innerHTML = card('Destination server', data.destination, 'dest_guild_id', 'dest_category_id', 'destination');
    }
    async function load() {
      try { render(await api('/api/servers')); } catch (err) { toast(err.message, 'error'); }
    }
    await load();
    const form = el('serverForm');
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const payload = {};
      fields.forEach((key) => { payload[key] = el(key).value.trim(); });
      try {
        const data = await api('/api/servers', { method: 'POST', body: payload });
        render(data);
        toast('Server configuration saved.', 'success');
      } catch (err) { toast(err.message, 'error'); }
    });
    form.addEventListener('click', async (event) => {
      const button = event.target.closest('button[data-reset]');
      if (!button) return;
      const key = button.dataset.reset;
      try {
        const data = await api('/api/settings/reset', { method: 'POST', body: { key } });
        render(data);
        toast(`${key} reset to the .env value.`, 'success');
      } catch (err) { toast(err.message, 'error'); }
    });
  }

  /* ================================================================== TICKETS */
  function directionLabel(message) {
    if (message.event_type === 'panel_reply') return 'Owner panel → Source';
    if (message.event_type === 'initial') return 'Bot → Ticket';
    if (message.event_type === 'trigger') return 'Trigger → Ticket';
    if (message.direction === 'source_to_dest') return message.event_type === 'owner_reply' ? 'Owner → Destination' : 'Source → Destination';
    if (message.direction === 'dest_to_source') return 'Destination → Source';
    return 'Bot → Destination';
  }

  async function initTickets() {
    let searchTimer = null;
    async function load() {
      const params = new URLSearchParams();
      const search = el('ticketSearch').value.trim();
      const status = el('ticketStatus').value;
      if (search) params.set('search', search);
      if (status) params.set('status', status);
      const tbody = el('ticketTable');
      try {
        const data = await api(`/api/tickets?${params.toString()}`);
        if (!data.tickets.length) {
          tbody.innerHTML = '<tr><td colspan="4" class="empty">No tickets match this filter.</td></tr>';
          return;
        }
        tbody.innerHTML = data.tickets.map((ticket) => {
          const actions = [];
          if (ticket.status === 'active') actions.push(`<button class="btn btn-sm btn-ghost" data-action="pause" data-id="${ticket.id}">Pause</button>`);
          if (ticket.status === 'paused') actions.push(`<button class="btn btn-sm btn-success" data-action="resume" data-id="${ticket.id}">Resume</button>`);
          if (ticket.pending_events > 0) actions.push(`<button class="btn btn-sm btn-danger" data-action="retry" data-id="${ticket.id}">Retry (${ticket.pending_events})</button>`);
          actions.push(`<button class="btn btn-sm btn-ghost" data-action="activity" data-id="${ticket.id}">Activity</button>`);
          if (ticket.status === 'active' || ticket.status === 'paused') {
            actions.push(`<button class="btn btn-sm btn-primary" data-action="reply" data-id="${ticket.id}">Reply</button>`);
          }
          if (ticket.status !== 'removed') actions.push(`<button class="btn btn-sm btn-danger" data-action="remove" data-id="${ticket.id}">Remove</button>`);
          return `<tr>` +
            `<td data-label="Ticket"><div class="cell-main">#${esc(ticket.source_channel_name)}</div>` +
              `<div class="cell-sub">source <code>${esc(ticket.source_channel_id)}</code> → destination ` +
              `${ticket.dest_channel_id ? `<code>${esc(ticket.dest_channel_id)}</code>` : '—'}</div>` +
              `<div class="cell-sub">${esc(ticket.channel_type || 'text')}${ticket.is_thread ? ' · thread' : ''} · created ${esc(fmtTime(ticket.created_at))}</div></td>` +
            `<td data-label="Status">${stateBadge(ticket.status)}${ticket.dead_events ? ' ' + badge('failed', 'red') : ''}` +
              `${ticket.pending_events ? ' ' + badge(`${ticket.pending_events} queued`, 'amber') : ''}</td>` +
            `<td data-label="Last activity">${esc(fmtTime(ticket.last_activity_at || ticket.updated_at))}</td>` +
            `<td data-label="Actions"><div class="cell-actions">${actions.join('')}</div></td>` +
            `</tr>`;
        }).join('');
      } catch (err) {
        tbody.innerHTML = `<tr><td colspan="4" class="empty">${esc(err.message)}</td></tr>`;
      }
    }

    el('ticketTable').addEventListener('click', async (event) => {
      const button = event.target.closest('button[data-action]');
      if (!button) return;
      const id = button.dataset.id;
      const action = button.dataset.action;
      if (action === 'pause' || action === 'resume') {
        try {
          await api(`/api/tickets/${id}/${action}`, { method: 'POST', body: {} });
          toast(action === 'pause' ? 'Synchronization paused.' : 'Synchronization resumed.', 'success');
          await load();
        } catch (err) { toast(err.message, 'error'); }
      } else if (action === 'retry') {
        try {
          const data = await api(`/api/tickets/${id}/retry`, { method: 'POST', body: {} });
          toast(data.message, 'success');
          await load();
        } catch (err) { toast(err.message, 'error'); }
      } else if (action === 'remove') {
        confirmModal('Remove mapping', 'This unmaps the ticket and stops synchronization. The channels stay in Discord and pending retries are cancelled.', 'Remove mapping', async () => {
          try {
            await api(`/api/tickets/${id}/remove`, { method: 'POST', body: {} });
            toast('Mapping removed.', 'success');
            await load();
          } catch (err) { toast(err.message, 'error'); return false; }
        });
      } else if (action === 'reply') {
        const body = document.createElement('div');
        body.innerHTML =
          `<p class="cell-sub">Sent to the source ticket by the bot with the transparent owner name. It does not use the owner's Discord account.</p>` +
          `<div class="field"><label for="replyContent">Reply text</label><textarea id="replyContent" maxlength="2000" required></textarea></div>` +
          `<div class="field"><label for="replyTo">Reply to message ID (optional)</label><input id="replyTo" type="text" inputmode="numeric" placeholder="Message ID from the ticket"></div>`;
        openModal({
          title: 'Owner reply',
          body,
          actions: [
            { label: 'Cancel', className: 'btn-ghost' },
            { label: 'Send reply', className: 'btn-primary', onClick: async () => {
              const content = $('#replyContent', body).value.trim();
              const replyTo = $('#replyTo', body).value.trim();
              if (!content) { toast('Write a reply first.', 'warn'); return false; }
              try {
                await api(`/api/tickets/${id}/reply`, { method: 'POST', body: { content, reply_to_message_id: replyTo || null } });
                toast('Owner reply delivered to the source ticket.', 'success');
                load();
              } catch (err) { toast(err.message, 'error'); return false; }
            } },
          ],
        });
      } else if (action === 'activity') {
        try {
          const data = await api(`/api/tickets/${id}`);
          const logs = data.logs.length ? data.logs.map((log) =>
            `<div class="list-item"><div class="grow"><div class="row">${badge(eventLabel(log.event_type), 'blue')}` +
            `<span class="meta">${esc(fmtTime(log.created_at))}</span></div><div class="text">${esc(log.message)}</div></div></div>`).join('')
            : '<p class="empty">No activity yet.</p>';
          const pending = data.pending_events.length ? data.pending_events.map((item) =>
            `<div class="list-item"><div class="grow"><div class="row">${badge(item.event_type, 'amber')}${stateBadge(item.status)}` +
            `<span class="meta">attempts ${esc(item.attempts)}/${esc(item.max_attempts)} · next ${esc(fmtTime(item.next_attempt_at))}</span></div>` +
            `<div class="meta">${esc(item.last_error || 'Waiting in queue')}</div></div></div>`).join('')
            : '<p class="empty">No failed or pending events for this ticket.</p>';
          const messages = data.messages.length ? data.messages.map((message) =>
            `<div class="list-item"><div class="grow"><div class="row">${badge(message.sender_name || 'Unknown', 'muted')}` +
            `${stateBadge(message.status)}<span class="meta">${esc(directionLabel(message))} · ${esc(fmtTime(message.created_at))}</span></div>` +
            `<div class="text pre-line">${esc(message.content_preview || '(no text)')}</div></div></div>`).join('')
            : '<p class="empty">No messages recorded yet.</p>';
          const html =
            `<dl class="kv"><dt>Source channel</dt><dd><code>${esc(data.ticket.source_channel_id)}</code></dd>` +
            `<dt>Destination channel</dt><dd><code>${esc(data.ticket.dest_channel_id || '—')}</code></dd>` +
            `<dt>Status</dt><dd>${stateBadge(data.ticket.status)}</dd>` +
            `<dt>Created</dt><dd>${esc(fmtTime(data.ticket.created_at))}</dd>` +
            `<dt>Last activity</dt><dd>${esc(fmtTime(data.ticket.last_activity_at || data.ticket.updated_at))}</dd></dl>` +
            `<h4 style="font-size:14px;margin-top:6px;">Recent messages</h4><div class="list">${messages}</div>` +
            `<h4 style="font-size:14px;margin-top:6px;">Retry queue</h4><div class="list">${pending}</div>` +
            `<h4 style="font-size:14px;margin-top:6px;">Activity</h4><div class="list">${logs}</div>`;
          openModal({ title: `Ticket #${data.ticket.source_channel_name}`, body: html, actions: [{ label: 'Close', className: 'btn-ghost' }] });
        } catch (err) { toast(err.message, 'error'); }
      }
    });

    el('ticketSearch').addEventListener('input', () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(load, 300);
    });
    el('ticketStatus').addEventListener('change', load);
    el('ticketRefresh').addEventListener('click', load);
    await load();
  }

  /* ================================================================== LIVE MESSAGES */
  async function initLive() {
    const MAX_ROWS = 100;
    let messages = [];
    const seen = new Set();

    function render() {
      const tbody = el('liveTable');
      if (!messages.length) {
        tbody.innerHTML = '<tr><td colspan="6" class="empty">No synchronized messages yet. New messages appear here automatically.</td></tr>';
        return;
      }
      tbody.innerHTML = messages.map((message) => (
        `<tr>` +
        `<td data-label="Ticket"><div class="cell-main">#${esc(message.ticket_name || '—')}</div><div class="cell-sub">${esc(message.event_type || 'message')}</div></td>` +
        `<td data-label="Sender">${esc(message.sender_name || 'Unknown')}</td>` +
        `<td data-label="Message"><div class="pre-line">${esc(message.content_preview || '(no text)')}</div>` +
          (message.error ? `<div class="cell-sub">${esc(message.error)}</div>` : '') + `</td>` +
        `<td data-label="Side">${esc(directionLabel(message))}</td>` +
        `<td data-label="Timestamp">${esc(fmtTime(message.created_at))}</td>` +
        `<td data-label="Status">${stateBadge(message.status)}</td>` +
        `</tr>`
      )).join('');
    }

    function upsert(message) {
      if (!message || !message.id) return;
      const index = messages.findIndex((item) => item.id === message.id);
      if (index >= 0) messages[index] = Object.assign({}, messages[index], message);
      else {
        if (seen.has(message.id)) return;
        messages.push(message);
      }
      seen.add(message.id);
      messages.sort((a, b) => b.id - a.id);
      if (messages.length > MAX_ROWS) messages = messages.slice(0, MAX_ROWS);
      render();
    }

    async function load() {
      try {
        const data = await api('/api/live/messages?limit=60');
        messages = data.messages.slice().sort((a, b) => b.id - a.id);
        seen.clear();
        messages.forEach((item) => seen.add(item.id));
        render();
      } catch (err) { toast(err.message, 'error'); }
    }

    function setLive(state, text) {
      const chip = el('liveStatus');
      if (!chip) return;
      chip.classList.remove('ok', 'bad', 'warn');
      if (state) chip.classList.add(state);
      el('liveStatusText').textContent = text;
    }

    await load();
    el('liveRefresh').addEventListener('click', load);

    if (window.EventSource) {
      const source = new EventSource('/api/live/stream');
      source.addEventListener('ready', () => setLive('ok', 'Live stream connected'));
      source.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data);
          if (['message', 'message_edit', 'message_delete'].includes(data.type) && data.message) {
            upsert(data.message);
          }
        } catch (err) { /* ignore malformed event */ }
      };
      source.onerror = () => setLive('warn', 'Reconnecting…');
      source.onopen = () => setLive('ok', 'Live stream connected');
      window.addEventListener('beforeunload', () => source.close());
    } else {
      setLive('warn', 'Live stream not supported; reload to refresh');
      setInterval(() => { if (!document.hidden) load(); }, 5000);
    }
  }

  /* ================================================================== REAL-TIME MONITOR */
  const MONITOR_TAGS = {
    bot_reconnected: 'CONNECTED', bot_disconnected: 'CONNECTED',
    ticket_detected: 'TICKET', channel_skipped: 'TICKET',
    channel_replicated: 'SYNC', channel_updated: 'SYNC', channel_deleted: 'SYNC',
    ticket_setup: 'SYNC', trigger_executed: 'SYNC', trigger_skipped: 'SYNC',
    duplicate_prevented: 'SYNC', retry_executed: 'SYNC',
    message_synchronized: 'MESSAGE', message_edited: 'MESSAGE', message_deleted: 'MESSAGE',
    owner_reply: 'OWNER', sync_failed: 'ERROR',
  };
  const monitorTagFor = (type) => MONITOR_TAGS[type] || 'GATEWAY';

  function monitorConsoleHtml(item) {
    const tag = item.tag || monitorTagFor(item.event_type);
    const kind = item.level === 'error' ? 'red' : (item.level === 'warning' ? 'amber' : 'blue');
    return `<div class="list-item"><div class="grow">` +
      `<div class="row">${badge(`[${tag}]`, kind)}${badge(eventLabel(item.event_type), 'muted')}` +
      `<span class="meta">${esc(fmtTime(item.created_at))}</span></div>` +
      `<div class="text">${esc(item.message)}</div></div></div>`;
  }

  async function initMonitor() {
    const MAX_CONSOLE = 120;
    let consoleEntries = [];
    let seenIds = new Set();

    function renderConsole() {
      const node = el('eventConsole');
      if (!node) return;
      node.innerHTML = consoleEntries.length
        ? consoleEntries.slice(-MAX_CONSOLE).map(monitorConsoleHtml).join('')
        : '<p class="empty">No events recorded yet.</p>';
    }

    function addConsole(entry) {
      if (!entry || !entry.message) return;
      if (entry.id !== undefined && entry.id !== null) {
        if (seenIds.has(entry.id)) return;
        seenIds.add(entry.id);
      }
      consoleEntries.push(entry);
      if (consoleEntries.length > MAX_CONSOLE) {
        consoleEntries = consoleEntries.slice(-MAX_CONSOLE);
        seenIds = new Set(consoleEntries.filter((item) => item.id !== undefined).map((item) => item.id));
      }
      renderConsole();
    }

    function sideCard(title, side) {
      const ok = side && side.connected;
      const access = side && side.category_access;
      const missing = (side && side.missing_permissions) || [];
      return `<div class="list-item"><div class="grow">` +
        `<div class="row"><strong>${esc(title)}</strong>` +
        `${ok ? badge('server connected', 'green') : badge('server not connected', 'red')} ` +
        `${access ? badge('category access OK', 'green') : badge('category access missing', 'red')}</div>` +
        `<div class="meta">Server: ${esc((side && side.guild_name) || '—')} <code>${esc((side && side.guild_id) || '—')}</code></div>` +
        `<div class="meta">Category: ${esc((side && side.category_name) || '—')} <code>${esc((side && side.category_id) || '—')}</code></div>` +
        (side && side.error ? `<div class="notice danger">${esc(side.error)}</div>` : '') +
        (missing.length ? `<div class="notice warn">Missing permissions: ${esc(missing.join(', '))}</div>` : '') +
        `</div></div>`;
    }

    function render(data) {
      const bot = data.bot || {};
      const gw = data.gateway || {};
      const source = data.source || {};
      const dest = data.destination || {};
      const event = data.last_received_event || {};
      const msg = data.last_received_message;
      const ticket = data.last_synchronized_ticket;
      const error = data.last_sync_error;
      const heartOk = gw.heartbeat_status === 'ok';
      const intents = gw.intents || {};
      setChip(bot.connected, bot.username, bot.dashboard_only);
      const cards = [
        ['Bot connection', bot.connected ? 'Connected' : 'Disconnected',
          bot.username || (bot.dashboard_only ? 'Dashboard-only mode' : 'No bot session'), bot.connected ? 'green' : 'amber'],
        ['Gateway heartbeat', String(gw.heartbeat_status || 'unknown'),
          gw.latency_ms === null || gw.latency_ms === undefined ? 'No heartbeat latency yet' : `${gw.latency_ms} ms latency`,
          heartOk ? 'green' : 'amber'],
        ['Source server', source.guild_name || 'Not checked',
          `Category: ${source.category_name || '—'}`, source.connected ? 'green' : 'amber'],
        ['Source category access', source.category_access ? 'Allowed' : 'Not verified',
          `Category ID ${source.category_id || '—'}`, source.category_access ? 'green' : 'red'],
        ['Destination server', dest.guild_name || 'Not checked',
          `Category: ${dest.category_name || '—'}`, dest.connected ? 'green' : 'amber'],
        ['Destination category access', dest.category_access ? 'Allowed' : 'Not verified',
          `Category ID ${dest.category_id || '—'}`, dest.category_access ? 'green' : 'red'],
        ['Message Content Intent', intents.message_content ? 'Enabled' : 'Not confirmed',
          `Guilds: ${intents.guilds ? 'on' : 'off'} · Guild messages: ${intents.guild_messages ? 'on' : 'off'}`,
          intents.message_content ? 'green' : 'amber'],
        ['Last received event', event.type || '—', fmtTime(event.at), ''],
      ];
      el('monitorGrid').innerHTML = cards.map(([label, value, sub, cls]) => (
        `<div class="stat ${cls}"><div class="label">${esc(label)}</div>` +
        `<div class="value">${esc(value)}</div><div class="sub">${esc(sub)}</div></div>`
      )).join('');
      el('monitorSides').innerHTML = sideCard('Source server', source) + sideCard('Destination server', dest);
      const detail = (label, value) => `<div class="list-item"><div class="grow">` +
        `<div class="meta">${esc(label)}</div><div class="text">${value}</div></div></div>`;
      el('monitorDetails').innerHTML =
        detail('Last received message', msg
          ? `${esc(msg.author || 'Unknown')}: ${esc(msg.content_preview || '(attachment)')} <span class="meta">${esc(fmtTime(msg.at))}</span>`
          : '<span class="meta">No ticket message received yet.</span>') +
        detail('Last synchronized ticket', ticket
          ? `#${esc(ticket.source_channel_name || '—')} · source <code>${esc(ticket.source_channel_id || '—')}</code> → destination <code>${esc(ticket.dest_channel_id || '—')}</code> <span class="meta">${esc(fmtTime(ticket.last_activity_at || ticket.updated_at))}</span>`
          : '<span class="meta">No ticket synchronized yet.</span>') +
        detail('Last synchronization error', error
          ? `${esc(error.message || '')} <span class="meta">${esc(fmtTime(error.created_at))}</span>`
          : '<span class="meta">No synchronization error recorded.</span>');
      (data.console || []).forEach((item) => addConsole(item));
      renderConsole();
    }

    async function load() {
      try {
        render(await api('/api/monitor'));
      } catch (err) { toast(err.message, 'error'); }
    }

    function setStream(state, text) {
      const chip = el('monitorStream');
      if (!chip) return;
      chip.classList.remove('ok', 'bad', 'warn');
      if (state) chip.classList.add(state);
      el('monitorStreamText').textContent = text;
    }

    await load();
    el('monitorRefresh').addEventListener('click', load);
    setInterval(() => { if (!document.hidden) load(); }, 5000);

    if (window.EventSource) {
      const source = new EventSource('/api/live/stream');
      source.addEventListener('ready', () => setStream('ok', 'Live stream connected'));
      source.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data);
          if (data.type === 'log' || data.type === 'error') {
            addConsole({
              id: data.id, event_type: data.event_type || data.category || 'log',
              level: data.level || (data.type === 'error' ? 'error' : 'info'),
              message: data.message, created_at: data.created_at,
            });
          }
        } catch (err) { /* ignore malformed event */ }
      };
      source.onerror = () => setStream('warn', 'Reconnecting…');
      source.onopen = () => setStream('ok', 'Live stream connected');
      window.addEventListener('beforeunload', () => source.close());
    } else {
      setStream('warn', 'Live stream not supported; polling every 5 seconds');
    }
  }

  /* ================================================================== TRIGGERS */
  async function initTriggers() {
    let triggers = [];

    function triggerForm(trigger) {
      const t = trigger || { name: '', keyword: '', match_mode: 'partial', case_sensitive: false, target: 'both', priority: 100, execution_limit: 1, delay_seconds: 0.5, enabled: true, responses: [] };
      const modeOptions = ['partial', 'exact', 'starts_with', 'regex'].map((mode) =>
        `<option value="${mode}" ${t.match_mode === mode ? 'selected' : ''}>${{ partial: 'Partial (contains)', exact: 'Exact match', starts_with: 'Starts with', regex: 'Regular expression' }[mode]}</option>`).join('');
      const targetOptions = [['both', 'Source + Destination'], ['source', 'Source ticket only'], ['destination', 'Destination ticket only']]
        .map(([value, label]) => `<option value="${value}" ${t.target === value ? 'selected' : ''}>${label}</option>`).join('');
      const wrapper = document.createElement('div');
      wrapper.innerHTML =
        `<div class="form-grid">` +
          `<div class="field"><label for="trName">Trigger name</label><input id="trName" type="text" maxlength="80" required value="${esc(t.name)}"></div>` +
          `<div class="field"><label for="trKeyword">Keyword (matched against the ticket name)</label><input id="trKeyword" type="text" maxlength="100" required value="${esc(t.keyword)}"></div>` +
          `<div class="field"><label for="trMatchMode">Matching mode</label><select id="trMatchMode">${modeOptions}</select></div>` +
          `<div class="field"><label for="trTarget">Send responses to</label><select id="trTarget">${targetOptions}</select></div>` +
          `<div class="field"><label for="trPriority">Priority (lower runs first, 1-1000)</label><input id="trPriority" type="number" min="1" max="1000" value="${esc(t.priority)}" required></div>` +
          `<div class="field"><label for="trLimit">Execution limit per ticket (1-100)</label><input id="trLimit" type="number" min="1" max="100" value="${esc(t.execution_limit)}" required></div>` +
          `<div class="field"><label for="trDelay">Delay between messages in seconds (0-60)</label><input id="trDelay" type="number" min="0" max="60" step="0.1" value="${esc(t.delay_seconds)}" required></div>` +
          `<div class="field"><label>Options</label><label class="checkbox"><input id="trCase" type="checkbox" ${t.case_sensitive ? 'checked' : ''}> Case sensitive</label>` +
          `<label class="checkbox"><input id="trEnabled" type="checkbox" ${t.enabled ? 'checked' : ''}> Enabled</label></div>` +
        `</div>` +
        `<div class="field"><label for="trResponses">Response messages (one per line, sent in order)</label>` +
        `<textarea id="trResponses" rows="5" required>${esc((t.responses || []).join('\n'))}</textarea>` +
        `<span class="help">The trigger runs once when a ticket is created, never on every message unless you raise the execution limit.</span></div>`;
      return wrapper;
    }

    function collect(wrapper) {
      return {
        name: $('#trName', wrapper).value.trim(),
        keyword: $('#trKeyword', wrapper).value.trim(),
        match_mode: $('#trMatchMode', wrapper).value,
        target: $('#trTarget', wrapper).value,
        priority: Number($('#trPriority', wrapper).value || 100),
        execution_limit: Number($('#trLimit', wrapper).value || 1),
        delay_seconds: Number($('#trDelay', wrapper).value || 0),
        case_sensitive: $('#trCase', wrapper).checked,
        enabled: $('#trEnabled', wrapper).checked,
        responses: $('#trResponses', wrapper).value,
      };
    }

    function renderExecution(execution) {
      return `<tr>` +
        `<td data-label="Time">${esc(fmtTime(execution.executed_at))}</td>` +
        `<td data-label="Trigger">${esc(execution.trigger_name)}</td>` +
        `<td data-label="Ticket">#${esc(execution.ticket_name || '—')}</td>` +
        `<td data-label="Status">${stateBadge(execution.status)}</td>` +
        `<td data-label="Detail">${esc(execution.detail || '—')}</td></tr>`;
    }

    function render(data) {
      triggers = data.triggers;
      const list = el('triggerList');
      if (!triggers.length) {
        list.innerHTML = '<p class="empty">No triggers yet. Create one with “New trigger”.</p>';
      } else {
        list.innerHTML = triggers.map((trigger) => {
          const responses = (trigger.responses || []).map((text) => `<div class="msg">${esc(text)}</div>`).join('') || '<div class="msg">(no responses — trigger will be skipped)</div>';
          return `<div class="card trigger-item">` +
            `<div class="trigger-top">` +
              `<div><div class="trigger-name">${esc(trigger.name)} ${trigger.enabled ? badge('enabled', 'green') : badge('disabled', 'muted')}</div>` +
              `<div class="trigger-keyword">keyword: <code>${esc(trigger.keyword)}</code> · id ${esc(trigger.id)}</div></div>` +
              `<div class="trigger-actions">` +
                `<button class="btn btn-sm ${trigger.enabled ? 'btn-ghost' : 'btn-success'}" data-action="toggle" data-id="${trigger.id}">${trigger.enabled ? 'Disable' : 'Enable'}</button>` +
                `<button class="btn btn-sm btn-ghost" data-action="edit" data-id="${trigger.id}">Edit</button>` +
                `<button class="btn btn-sm btn-danger" data-action="delete" data-id="${trigger.id}">Delete</button>` +
              `</div>` +
            `</div>` +
            `<div class="trigger-meta">` +
              badge(`match: ${trigger.match_mode}`, 'blue') +
              badge(trigger.case_sensitive ? 'case sensitive' : 'case insensitive', 'muted') +
              badge(`target: ${trigger.target}`, 'blue') +
              badge(`priority ${trigger.priority}`, 'muted') +
              badge(`limit ${trigger.execution_limit} per ticket`, 'muted') +
              badge(`delay ${trigger.delay_seconds}s`, 'muted') +
            `</div>` +
            `<div class="trigger-responses">${responses}</div>` +
            `</div>`;
        }).join('');
      }
      const executions = data.executions || [];
      el('executionList').innerHTML = executions.length
        ? executions.map(renderExecution).join('')
        : '<tr><td colspan="5" class="empty">No trigger executions recorded yet.</td></tr>';
    }

    async function load() {
      try { render(await api('/api/triggers')); } catch (err) { toast(err.message, 'error'); }
    }

    el('triggerList').addEventListener('click', async (event) => {
      const button = event.target.closest('button[data-action]');
      if (!button) return;
      const id = Number(button.dataset.id);
      const action = button.dataset.action;
      const trigger = triggers.find((item) => item.id === id);
      if (!trigger) return;
      if (action === 'toggle') {
        try {
          await api(`/api/triggers/${id}/toggle`, { method: 'POST', body: { enabled: !trigger.enabled } });
          toast(`Trigger ${trigger.enabled ? 'disabled' : 'enabled'}.`, 'success');
          await load();
        } catch (err) { toast(err.message, 'error'); }
      } else if (action === 'delete') {
        confirmModal('Delete trigger', `Delete “${trigger.name}”? Its execution history is removed too.`, 'Delete trigger', async () => {
          try {
            await api(`/api/triggers/${id}`, { method: 'DELETE' });
            toast('Trigger deleted.', 'success');
            await load();
          } catch (err) { toast(err.message, 'error'); return false; }
        });
      } else if (action === 'edit') {
        const wrapper = triggerForm(trigger);
        openModal({
          title: `Edit trigger: ${trigger.name}`,
          body: wrapper,
          actions: [
            { label: 'Cancel', className: 'btn-ghost' },
            { label: 'Save changes', className: 'btn-primary', onClick: async () => {
              try {
                await api(`/api/triggers/${id}`, { method: 'PUT', body: collect(wrapper) });
                toast('Trigger saved.', 'success');
                await load();
              } catch (err) { toast(err.message, 'error'); return false; }
            } },
          ],
        });
      }
    });

    el('newTriggerBtn').addEventListener('click', () => {
      const wrapper = triggerForm(null);
      openModal({
        title: 'New trigger',
        body: wrapper,
        actions: [
          { label: 'Cancel', className: 'btn-ghost' },
          { label: 'Create trigger', className: 'btn-primary', onClick: async () => {
            try {
              await api('/api/triggers', { method: 'POST', body: collect(wrapper) });
              toast('Trigger created.', 'success');
              await load();
            } catch (err) { toast(err.message, 'error'); return false; }
          } },
        ],
      });
    });

    await load();
  }

  /* ================================================================== TEMPLATES */
  async function initTemplates() {
    let templates = [];

    function render(data) {
      templates = data.templates || [];
      const hint = el('templateModeHint');
      if (hint) hint.textContent = data.send_initial_messages ? 'Initial messages are ON' : 'Initial messages are OFF (Advanced Settings)';
      const list = el('templateList');
      if (!templates.length) {
        list.innerHTML = '<p class="empty">No initial messages. Add one above.</p>';
        return;
      }
      list.innerHTML = templates.map((template, index) => (
        `<div class="list-item">` +
          `<div class="order-num">${index + 1}</div>` +
          `<div class="grow"><div class="pre-line text">${esc(template.content)}</div>` +
            `<div class="meta">delay after: ${esc(template.delay_seconds)}s · ${template.enabled ? badge('enabled', 'green') : badge('disabled', 'muted')}</div></div>` +
          `<div class="cell-actions">` +
            `<button class="btn btn-sm btn-ghost" data-action="up" data-id="${template.id}" ${index === 0 ? 'disabled' : ''} title="Move up">↑</button>` +
            `<button class="btn btn-sm btn-ghost" data-action="down" data-id="${template.id}" ${index === templates.length - 1 ? 'disabled' : ''} title="Move down">↓</button>` +
            `<button class="btn btn-sm ${template.enabled ? 'btn-ghost' : 'btn-success'}" data-action="toggle" data-id="${template.id}">${template.enabled ? 'Disable' : 'Enable'}</button>` +
            `<button class="btn btn-sm btn-ghost" data-action="edit" data-id="${template.id}">Edit</button>` +
            `<button class="btn btn-sm btn-danger" data-action="delete" data-id="${template.id}">Delete</button>` +
          `</div>` +
        `</div>`
      )).join('');
    }

    async function load() {
      try { render(await api('/api/templates')); } catch (err) { toast(err.message, 'error'); }
    }

    el('templateForm').addEventListener('submit', async (event) => {
      event.preventDefault();
      const content = el('templateContent').value.trim();
      const delay = Number(el('templateDelay').value || 0);
      if (!content) { toast('Write the message text first.', 'warn'); return; }
      try {
        await api('/api/templates', { method: 'POST', body: { content, delay_seconds: delay, enabled: true } });
        el('templateContent').value = '';
        el('templateDelay').value = '0';
        toast('Initial message added.', 'success');
        await load();
      } catch (err) { toast(err.message, 'error'); }
    });

    el('templateList').addEventListener('click', async (event) => {
      const button = event.target.closest('button[data-action]');
      if (!button) return;
      const id = Number(button.dataset.id);
      const action = button.dataset.action;
      const template = templates.find((item) => item.id === id);
      if (!template) return;
      try {
        if (action === 'up' || action === 'down') {
          const data = await api(`/api/templates/${id}/move`, { method: 'POST', body: { direction: action } });
          render(Object.assign({ send_initial_messages: el('templateModeHint').textContent.includes('ON') }, data));
          return;
        }
        if (action === 'toggle') {
          await api(`/api/templates/${id}/toggle`, { method: 'POST', body: { enabled: !template.enabled } });
          await load();
          return;
        }
        if (action === 'delete') {
          confirmModal('Delete message', 'Delete this initial message from the sequence?', 'Delete message', async () => {
            try {
              await api(`/api/templates/${id}`, { method: 'DELETE' });
              toast('Initial message deleted.', 'success');
              await load();
            } catch (err) { toast(err.message, 'error'); return false; }
          });
          return;
        }
        if (action === 'edit') {
          const wrapper = document.createElement('div');
          wrapper.innerHTML = `<div class="field"><label for="tplEditContent">Message text</label><textarea id="tplEditContent" maxlength="2000" required>${esc(template.content)}</textarea></div>` +
            `<div class="field"><label for="tplEditDelay">Delay after this message (s)</label><input id="tplEditDelay" type="number" min="0" max="60" step="0.1" value="${esc(template.delay_seconds)}"></div>`;
          openModal({
            title: 'Edit initial message',
            body: wrapper,
            actions: [
              { label: 'Cancel', className: 'btn-ghost' },
              { label: 'Save', className: 'btn-primary', onClick: async () => {
                try {
                  await api(`/api/templates/${id}`, { method: 'PUT', body: {
                    content: $('#tplEditContent', wrapper).value.trim(),
                    delay_seconds: Number($('#tplEditDelay', wrapper).value || 0),
                  } });
                  toast('Initial message saved.', 'success');
                  await load();
                } catch (err) { toast(err.message, 'error'); return false; }
              } },
            ],
          });
        }
      } catch (err) { toast(err.message, 'error'); }
    });

    await load();
  }

  /* ================================================================== LOGS */
  async function initLogs() {
    let typesLoaded = false;
    let timer = null;

    async function load() {
      const params = new URLSearchParams();
      const eventType = el('logEventType').value;
      const level = el('logLevel') ? el('logLevel').value : '';
      const search = el('logSearch').value.trim();
      if (level) params.set('level', level);
      if (eventType) params.set('event_type', eventType);
      if (search) params.set('search', search);
      params.set('limit', '150');
      try {
        const data = await api(`/api/logs?${params.toString()}`);
        if (!typesLoaded) {
          const select = el('logEventType');
          (data.event_types || []).forEach((type) => {
            const option = document.createElement('option');
            option.value = type;
            option.textContent = eventLabel(type);
            select.appendChild(option);
          });
          typesLoaded = true;
        }
        const tbody = el('logTable');
        tbody.innerHTML = data.logs.length
          ? data.logs.map((log) => `<tr>` +
              `<td data-label="Time">${esc(fmtTime(log.created_at))}</td>` +
              `<td data-label="Event">${badge(eventLabel(log.event_type), log.level === 'error' || String(log.event_type).includes('fail') || log.event_type === 'bot_disconnected' ? 'red' : (log.level === 'warning' || log.event_type === 'duplicate_prevented' ? 'amber' : 'blue'))} <span class="cell-sub">${esc(log.level || 'info')}</span></td>` +
              `<td data-label="Message">${esc(log.message)}</td>` +
              `<td data-label="Detail"><span class="cell-sub pre-line">${esc(log.detail || '—')}</span></td></tr>`).join('')
          : '<tr><td colspan="4" class="empty">No log entries match this filter.</td></tr>';
      } catch (err) {
        el('logTable').innerHTML = `<tr><td colspan="4" class="empty">${esc(err.message)}</td></tr>`;
      }
    }

    el('logEventType').addEventListener('change', load);
    if (el('logLevel')) el('logLevel').addEventListener('change', load);
    el('logSearch').addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(load, 300); });
    el('logRefresh').addEventListener('click', load);
    await load();
    setInterval(() => { if (!document.hidden) load(); }, 6000);
  }

  /* ================================================================== ERRORS */
  async function initErrors() {
    async function load() {
      const params = new URLSearchParams();
      const resolved = el('errorFilter').value;
      if (resolved !== '') params.set('resolved', resolved);
      params.set('limit', '150');
      try {
        const data = await api(`/api/errors?${params.toString()}`);
        const list = el('errorList');
        if (!data.errors.length) {
          list.innerHTML = '<p class="empty">No error entries match this filter.</p>';
          return;
        }
        list.innerHTML = data.errors.map((item) => (
          `<div class="list-item"><div class="grow">` +
            `<div class="row">${badge(item.category, 'red')}${item.resolved ? badge('resolved', 'green') : badge('open', 'amber')}` +
            `<span class="meta">${esc(fmtTime(item.created_at))}</span></div>` +
            `<div class="text" style="margin-top:4px;">${esc(item.message)}</div>` +
            (item.detail ? `<details style="margin-top:6px;"><summary class="cell-sub" style="cursor:pointer;">Technical details</summary><pre class="pre-line mono" style="white-space:pre-wrap;margin:8px 0 0;color:var(--muted);font-size:12px;">${esc(item.detail)}</pre></details>` : '') +
            (!item.resolved ? `<div style="margin-top:8px;"><button class="btn btn-sm btn-success" data-action="resolve" data-id="${item.id}">Mark resolved</button></div>` : '') +
          `</div></div>`
        )).join('');
      } catch (err) { toast(err.message, 'error'); }
    }

    el('errorList').addEventListener('click', async (event) => {
      const button = event.target.closest('button[data-action="resolve"]');
      if (!button) return;
      try {
        await api(`/api/errors/${button.dataset.id}/resolve`, { method: 'POST', body: {} });
        toast('Error marked as resolved.', 'success');
        await load();
      } catch (err) { toast(err.message, 'error'); }
    });
    el('errorFilter').addEventListener('change', load);
    el('errorRefresh').addEventListener('click', load);
    if (el('retryFailedBtn')) {
      el('retryFailedBtn').addEventListener('click', async () => {
        try {
          const data = await api('/api/retry-failed', { method: 'POST', body: {} });
          toast(data.message, 'success');
          await load();
        } catch (err) { toast(err.message, 'error'); }
      });
    }
    el('resolveAllBtn').addEventListener('click', () => {
      confirmModal('Resolve all errors', 'Mark every open error entry as resolved? The log entries are kept.', 'Resolve all', async () => {
        try {
          const data = await api('/api/errors/resolve-all', { method: 'POST', body: {} });
          toast(`${data.resolved} error(s) resolved.`, 'success');
          await load();
        } catch (err) { toast(err.message, 'error'); return false; }
      });
    });
    await load();
  }

  /* ================================================================== SETTINGS */
  async function initSettings() {
    const booleans = ['sync_enabled', 'mirror_deletions', 'sync_edits', 'sync_deletes', 'send_initial_messages', 'use_webhooks'];
    const numbers = ['retry_max_attempts', 'retry_base_delay', 'retry_max_delay', 'max_attachment_mb'];

    function render(data) {
      booleans.forEach((key) => { const input = el(key); if (input) input.checked = Boolean(data.settings[key]); });
      numbers.forEach((key) => { const input = el(key); if (input) input.value = data.settings[key]; });
      const envNotice = el('settingsEnvInfo');
      if (envNotice && data.env_values) {
        const diffs = data.mismatches || [];
        const keys = ['sync_enabled', 'mirror_deletions', 'sync_edits', 'sync_deletes',
          'send_initial_messages', 'use_webhooks', 'retry_max_attempts', 'retry_base_delay',
          'retry_max_delay', 'max_attachment_mb'];
        const envText = keys.map((key) => `${key}=${data.env_values[key]}`).join(' · ');
        envNotice.innerHTML = (diffs.length
          ? `<div class="notice warn">Database values differ from .env for: ${esc(diffs.join(', '))}. Use “Reset to .env” to restore a value.</div>`
          : '<div class="notice">Database values match .env for these settings.</div>') +
          `<div class="cell-sub">.env values: ${esc(envText)}</div>`;
      }
      const env = data.environment;
      if (env) el('envInfo').innerHTML =
        `<dt>Bot token</dt><dd>${env.bot_token_configured ? badge('configured in .env', 'green') : badge('not set', 'red')} <span class="cell-sub">value never shown</span></dd>` +
        `<dt>Dashboard password</dt><dd>${env.dashboard_password_configured ? badge('configured in .env', 'green') : badge('not set — login locked', 'red')} <span class="cell-sub">value never shown</span></dd>` +
        `<dt>Database</dt><dd><code>${esc(env.database_path)}</code></dd>` +
        `<dt>Log file</dt><dd><code>${esc(env.log_file)}</code></dd>` +
        `<dt>Generated images</dt><dd><code>${esc(env.images_dir)}</code></dd>`;
    }

    async function load() {
      try { render(await api('/api/settings')); } catch (err) { toast(err.message, 'error'); }
    }

    el('settingsForm').addEventListener('submit', async (event) => {
      event.preventDefault();
      const payload = {};
      booleans.forEach((key) => { const input = el(key); if (input) payload[key] = input.checked; });
      numbers.forEach((key) => { const input = el(key); if (input) payload[key] = input.value; });
      try {
        const data = await api('/api/settings', { method: 'POST', body: payload });
        render(data);
        toast('Settings saved.', 'success');
      } catch (err) { toast(err.message, 'error'); }
    });
    el('settingsForm').addEventListener('click', async (event) => {
      const button = event.target.closest('button[data-reset]');
      if (!button) return;
      const key = button.dataset.reset;
      try {
        const data = await api('/api/settings/reset', { method: 'POST', body: { key } });
        render(data);
        toast(`${key} reset to the .env value.`, 'success');
      } catch (err) { toast(err.message, 'error'); }
    });

    await load();
  }

  /* ------------------------------------------------------------------ boot */
  document.addEventListener('DOMContentLoaded', () => {
    initNav();
    const pages = {
      overview: initOverview,
      authentication: initAuthentication,
      servers: initServers,
      tickets: initTickets,
      live: initLive,
      monitor: initMonitor,
      triggers: initTriggers,
      templates: initTemplates,
      logs: initLogs,
      errors: initErrors,
      settings: initSettings,
    };
    if (pages[page]) {
      Promise.resolve(pages[page]()).catch((err) => toast(err.message || 'Page failed to load', 'error'));
    }
    if (page && page !== 'overview' && page !== 'login') loadChip();
  });
})();
