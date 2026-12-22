/* Minty UI Kit — shared interactions for every page.
 * No framework or build step required. Bootstrap 5 JS is loaded before this file.
 */
(() => {
  'use strict';

  // Only the subscription form loads this script with the admin marker.
  if (document.currentScript?.hasAttribute('data-minty-plan')) {
    const plan = document.getElementById('id_plan');
    const start = document.getElementById('id_starts_at');
    const end = document.getElementById('id_ends_at');
    if (!plan || !start || !end || plan.disabled) return;
    const original = end.value;
    const preview = () => {
      const days = Number(plan.selectedOptions[0]?.dataset.days);
      end.readOnly = Boolean(plan.value);
      if (!plan.value) {
        end.value = original;
        return;
      }
      // A datetime-local value describes Minty wall time. Never convert it
      // through the browser's time zone or its daylight-saving rules.
      if (plan.value === end.dataset.plan && start.valueAsNumber === Date.parse(end.dataset.start + 'Z')) {
        end.value = original;
        return;
      }
      const until = new Date(start.valueAsNumber + days * 86400000);
      end.value = days > 0 && until.getUTCFullYear() <= 9999 ? until.toISOString().slice(0, 19) : '';
    };
    plan.addEventListener('change', preview);
    start.addEventListener('input', preview);
    start.addEventListener('change', preview);
    preview();
    return;
  }

  const upgrade = document.getElementById('planUpgrade');
  if (upgrade) {
    const names = {kitchen: 'Kitchen and KOT', tables: 'Tables and dine-in', inventory: 'Inventory management',
      roles: 'Role management', reports: 'Reports', max_outlets: 'Additional outlets',
      daily_users: 'Daily user limit', daily_orders: 'Daily order limit'};
    const openUpgrade = (key, message) => {
      if (!Object.hasOwn(names, key) || upgrade.open) return;
      upgrade.querySelector('h2').textContent = names[key];
      upgrade.querySelector('#planUpgradeCopy').textContent = message ||
        'Upgrade your plan or contact Minty Administration to enable this feature.';
      const parent = document.querySelector('.modal.show, dialog[open]');
      if (parent) {
        parent.append(upgrade);
        upgrade.addEventListener('close', () => document.body.append(upgrade), {once: true});
      }
      upgrade.showModal();
    };
    const guard = event => {
      const control = event.target.closest('[data-plan-lock]');
      if (!control) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      openUpgrade(control.dataset.planLock);
    };
    document.addEventListener('click', guard, true);
    document.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === ' ') guard(event);
    }, true);
    document.addEventListener('minty:plan-lock', event => openUpgrade(event.detail.plan_lock, event.detail.error));
  }

  function showChromeWarning() {
    if (window.self !== window.top) return;
    const ua = navigator.userAgent;
    const brands = navigator.userAgentData?.brands;
    const other = navigator.brave || /Edg(?:A|iOS|e)?\/|OPR\/|OPiOS\/|SamsungBrowser|Vivaldi|YaBrowser|DuckDuckGo|UCBrowser|MiuiBrowser|HuaweiBrowser|Chromium\/|; wv\)|FBAN|FBAV|Instagram/i.test(ua);
    const chrome = brands?.length
      ? brands.some(({ brand }) => brand === 'Google Chrome')
      : /(?:Chrome|CriOS)\//.test(ua);
    if (chrome && !other) return;

    const key = 'minty.printWarning.dismissed';
    try {
      if (sessionStorage.getItem(key)) return;
    } catch { /* Storage may be disabled. */ }

    const ios = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
    const dialog = document.createElement('dialog');
    dialog.className = 'minty-print-warning workspace-printer-dialog';
    dialog.setAttribute('aria-labelledby', 'printWarningTitle');
    dialog.setAttribute('aria-describedby', 'printWarningText');
    dialog.innerHTML = `
      <header>
        <div>
          <span>Minty · Printing</span>
          <h2 id="printWarningTitle">Printing may<br>be limited</h2>
        </div>
        <svg width="92" height="92" viewBox="0 0 92 92" aria-hidden="true" fill="none">
          <path d="M23 36V9l6 4 6-4 6 4 6-4 6 4 6-4 6 4v23" fill="white"/>
          <path d="M31 21h25M31 27h15" stroke="#89ad9e" stroke-width="3" stroke-linecap="round"/>
          <rect x="9" y="33" width="70" height="37" rx="10" fill="#8bb4a2"/>
          <rect x="9" y="31" width="70" height="34" rx="10" fill="#d9f477"/>
          <circle cx="20" cy="41" r="2.5" fill="#18392f"/>
          <path d="M20 54h48" stroke="#18392f" stroke-width="5" stroke-linecap="round"/>
          <path d="M24 55h40v26l-5-3-5 3-5-3-5 3-5-3-5 3-5-3-5 3Z" fill="white"/>
          <path d="M32 63h24M32 69h13" stroke="#89ad9e" stroke-width="3" stroke-linecap="round"/>
          <circle cx="74" cy="23" r="16" fill="#245644" stroke="#d9f477" stroke-width="2"/>
          <path d="m69 18 10 10-5 4V14l5 4-10 10" stroke="white" stroke-width="2" stroke-linejoin="round"/>
        </svg>
      </header>
      <div class="mpw-body">
        <p id="printWarningText">For Bluetooth thermal printing, use <strong>Google Chrome</strong> on a device that supports Web Bluetooth. You can keep billing here.</p>
        <div class="workspace-printer-actions">
          <button type="button" class="btn btn-light-soft" autofocus>Ignore</button>
          <button type="button" class="btn btn-primary-soft">Open in Chrome
            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path d="M3 13 13 3M4 3h9v9" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
            </svg>
          </button>
        </div>
        <div class="mpw-copy">
          <span role="status">Prefer to switch manually?</span>
          <button type="button">
            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
              <rect x="5.5" y="5.5" width="9" height="9" rx="2"/><path d="M10 4V3a1.5 1.5 0 0 0-1.5-1.5H3A1.5 1.5 0 0 0 1.5 3v5.5A1.5 1.5 0 0 0 3 10h1"/>
            </svg>
            <span>Copy URL</span>
          </button>
        </div>
      </div>`;
    const [ignore, launch, copy] = dialog.querySelectorAll('button');
    const status = dialog.querySelector('[role="status"]');
    if (ios) {
      dialog.querySelector('p').textContent = 'Bluetooth printing may still be unavailable in Chrome on iPhone or iPad. You can keep billing here or print from a supported device.';
    }
    const dismiss = () => {
      try { sessionStorage.setItem(key, '1'); } catch { /* Still allow dismissal. */ }
      dialog.remove();
    };
    dialog.addEventListener('close', dismiss);
    ignore.onclick = () => dialog.close ? dialog.close() : dismiss();

    // Share only known page routes. Never forward filters, tokens, fragments,
    // record IDs or action endpoints to another app or the clipboard.
    function pageUrl() {
      const url = new URL(location.href);
      const local = url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
      if (!window.isSecureContext || (url.protocol !== 'https:' && !local) || url.username || url.password) {
        status.textContent = 'Use a secure Minty connection to share this page.';
        return null;
      }
      const page = /^\/main\/(?:auth|dashboard|pos|orders|kitchen|reservation|categories|items|inventory|addons|coupons|tables|customers|invoices|payments|users|permissions|reports|store-settings|tax|print-settings|payment-types|delivery|notifications|organisation-settings)\/$/;
      return new URL(page.test(url.pathname) ? url.pathname : '/main/auth/', url.origin);
    }

    copy.onclick = async () => {
      const url = pageUrl();
      if (!url) return;
      const label = copy.querySelector('span');
      try {
        await navigator.clipboard.writeText(url.href);
        label.textContent = 'Copied!';
        status.textContent = 'Paste into Chrome’s address bar.';
      } catch {
        label.textContent = 'Copy URL';
        status.textContent = 'Copy unavailable. Open Minty directly in Chrome.';
      }
    };

    launch.onclick = () => {
      const url = pageUrl();
      if (!url) return;
      const { href, protocol } = url;
      const rest = href.slice(protocol.length);
      status.textContent = 'If Chrome stays closed, copy and paste the link into Chrome.';
      let target;
      if (/Android/i.test(ua)) {
        target = `intent:${rest}#Intent;scheme=${protocol.slice(0, -1)};package=com.android.chrome;end`;
      } else if (ios) {
        target = (protocol === 'https:' ? 'googlechromes:' : 'googlechrome:') + rest;
      } else {
        target = 'google-chrome://' + href;
      }
      // Keep the user gesture. External protocol handling depends on the OS.
      try { location.assign(target); } catch {
        status.textContent = 'Launch blocked. Copy the link and paste it into Chrome.';
      }
    };
    document.body.append(dialog);
    if (dialog.showModal) dialog.showModal();
    else dialog.setAttribute('open', '');
  }

  showChromeWarning();
  // Standalone pages share the warning without binding workspace interactions.
  if (document.currentScript?.hasAttribute('data-print-warning-only')) return;

  const $ = (selector, scope = document) => scope.querySelector(selector);
  const $$ = (selector, scope = document) => [...scope.querySelectorAll(selector)];
  const money = (value) => new Intl.NumberFormat('en-IN', {
    style: 'currency', currency: 'INR', maximumFractionDigits: 2
  }).format(Number(value || 0));

  const app = window.VersaBill = window.VersaBill || {};
  app.money = money;

  // Keep confirmations above the page and modal stacking contexts.
  const toastHost = $('#toastContainer');
  if (toastHost) document.body.append(toastHost);
  const icons = {success:'check-circle-fill', warning:'exclamation-triangle-fill',
    danger:'exclamation-circle-fill', info:'info-circle-fill'};
  app.toast = (message, tone = 'success') => {
    if (!toastHost || !message) return;
    if (tone === 'error') tone = 'danger';
    if (!Object.hasOwn(icons, tone)) tone = 'info';
    const toast = document.createElement('div');
    toast.className = 'mint-toast mint-' + tone;
    toast.setAttribute('role', tone === 'danger' ? 'alert' : 'status');
    const icon = document.createElement('i');
    icon.className = 'bi bi-' + icons[tone];
    icon.setAttribute('aria-hidden', 'true');
    const text = document.createElement('span');
    text.textContent = message;
    const close = document.createElement('button');
    close.className = 'btn-close';
    close.type = 'button';
    close.ariaLabel = 'Dismiss message';
    toast.append(icon, text, close);
    toastHost.append(toast);
    const cards = $$('.mint-toast', toastHost);
    if (cards.length > 3) cards[0].remove();
    let timer;
    const pause = () => clearTimeout(timer);
    const start = () => {
      pause();
      timer = setTimeout(() => toast.remove(), tone === 'success' ? 4000 : 7000);
    };
    close.onclick = () => { pause(); toast.remove(); };
    toast.onmouseenter = toast.onfocusin = pause;
    toast.onmouseleave = toast.onfocusout = start;
    start();
  };
  $$('[data-minty-flash]').forEach(node => {
    app.toast(node.textContent.trim(), node.dataset.mintyFlash);
    node.remove();
  });

  // Mobile sidebar and scrim.
  const sidebar = $('#appSidebar');
  const scrim = $('#sidebarScrim');
  const closeSidebar = () => {
    sidebar?.classList.remove('open');
    scrim?.classList.remove('show');
    document.body.classList.remove('sidebar-visible');
  };
  $('#sidebarToggle')?.addEventListener('click', () => {
    sidebar?.classList.toggle('open');
    scrim?.classList.toggle('show');
    document.body.classList.toggle('sidebar-visible', sidebar?.classList.contains('open'));
  });
  scrim?.addEventListener('click', closeSidebar);
  $$('.side-link').forEach(link => link.addEventListener('click', closeSidebar));

  // Friendly date label without hard-coding the demo date.
  const dateTarget = $('#topDate');
  if (dateTarget) {
    dateTarget.textContent = new Intl.DateTimeFormat('en-IN', {
      weekday: 'short', day: '2-digit', month: 'short', year: 'numeric'
    }).format(new Date());
  }

  // Workspace actions are server-backed, not demo controls.
  const csrfToken = () => document.cookie.split('; ').find(row => row.startsWith('csrftoken='))?.split('=')[1] || '';

  const inbox = $('#workspaceNotificationPanel[data-feed]');
  const bell = $('.notification-btn');
  let connected = false;
  if (inbox && bell) {
    const body = $('[data-feed-body]', inbox);
    const status = $('[data-feed-status]', inbox);
    const read = $('[data-feed-read]', inbox);
    const ping = $('.notification-ping', bell);
    const storageKey = 'minty.bell.' + inbox.dataset.scope;
    const start = Number(inbox.dataset.start);
    let revision = Number(inbox.dataset.seen);
    let boardRevision = start;
    let cursor, lastHtml, timer, busy = false, dirty = false, opened = false, stopped = false;
    const notify = unread => {
      ping.hidden = !unread;
      bell.ariaLabel = unread ? 'Workspace notifications, unread updates' : 'Workspace notifications';
    };
    try {
      const saved = JSON.parse(sessionStorage.getItem(storageKey));
      if (saved?.at > revision && saved.at <= start) {
        revision = saved.at;
        notify(saved.unread);
      }
    } catch { /* Storage is optional. */ }

    function changed() {
      dirty = true;
      cursor = null;
      read.disabled = true;
      if (document.hidden || busy || stopped || timer) return;
      timer = setTimeout(() => { timer = null; refresh(); }, 100);
    }

    async function refresh(mark = false) {
      if (document.hidden || stopped || busy) return;
      clearTimeout(timer);
      timer = null;
      busy = true;
      dirty = false;
      const full = opened;
      const version = revision;
      read.disabled = true;
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 10000);
      try {
        const options = {cache:'no-store', credentials:'same-origin', redirect:'error',
          signal:controller.signal, headers:{Accept:'application/json'}};
        if (mark) {
          options.method = 'POST';
          options.headers['X-CSRFToken'] = csrfToken() || $('[name=csrfmiddlewaretoken]')?.value;
          options.body = new URLSearchParams({cursor});
        }
        const response = await fetch(inbox.dataset.feed + (full ? '&open=1' : ''), options);
        if (!response.ok) {
          stopped = [401,402,403,409].includes(response.status);
          if (stopped) {
            transport?.abort();
            notify(false);
            body.replaceChildren();
          }
          throw new Error();
        }
        const data = await response.json();
        const unread = !mark && data.unread;
        notify(unread);
        try { sessionStorage.setItem(storageKey, JSON.stringify({at:version, unread})); } catch {}
        if (mark) {
          $$('.notification-item.unread', body).forEach(node => node.classList.remove('unread'));
          lastHtml = null;
        } else if (full) {
          if (!dirty) cursor = data.cursor;
          if (lastHtml !== data.html) {
            lastHtml = data.html;
            body.innerHTML = lastHtml;
          }
          read.disabled = dirty || !unread;
        }
        status.textContent = unread ? 'New updates' : 'Up to date';
      } catch {
        cursor = null;
        status.textContent = stopped ? 'Reload to update your workspace.' : 'Reopen notifications to try again.';
        if (mark) app.toast('Unable to mark notifications as read.', 'warning');
      } finally {
        clearTimeout(timeout);
        busy = false;
        if (dirty || (opened && !full)) changed();
      }
    }
    inbox.addEventListener('show.bs.offcanvas', () => {
      opened = true;
      if (stopped || busy || (connected && cursor && !dirty)) return;
      status.textContent = 'Checking for updates…';
      refresh();
    });
    inbox.addEventListener('hidden.bs.offcanvas', () => { opened = false; });
    read.addEventListener('click', () => { if (cursor) refresh(true); });
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && dirty) changed();
    });
    for (const deadline of inbox.dataset.deadlines.split(',').filter(Boolean)) {
      setTimeout(changed, Math.max(0, Number(deadline) - Date.now() + 500));
    }

    // One stream per workspace page. Reconnection only checks event revisions.
    let transport, reconnect, delay = 1000, suspended = false;
    function receive(line) {
      const event = /^data: ([knqr]) (\d+)$/.exec(line);
      if (!event) return;
      const kind = event[1], stamp = Number(event[2]);
      if ((kind === 'k' || kind === 'q') && stamp > boardRevision) {
        boardRevision = stamp;
        document.dispatchEvent(new Event('minty:kitchen'));
      }
      if (kind !== 'q' && stamp > revision) {
        revision = stamp;
        if (kind !== 'r' || (!busy && !ping.hidden)) changed();
      }
    }
    function state(value) {
      connected = value;
      document.dispatchEvent(new Event('minty:connection'));
    }
    async function connect() {
      clearTimeout(reconnect);
      if (suspended || transport || stopped || document.hidden || !navigator.onLine) return;
      const controller = transport = new AbortController();
      try {
        const response = await fetch('/main/live/', {
          headers:{'X-Minty-Live':inbox.dataset.live}, cache:'no-store',
          credentials:'same-origin', redirect:'error', signal:controller.signal
        });
        if ([401,403,404].includes(response.status)) {
          status.textContent = 'Reload this page to resume live updates.';
          suspended = true;
          return;
        }
        if (!response.ok || !response.headers.get('Content-Type')?.startsWith('text/event-stream')) throw new Error();
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        while (true) {
          const {value, done} = await reader.read();
          if (done) break;
          if (!connected) state(true);
          else delay = 1000;
          const lines = (buffer + decoder.decode(value, {stream:true})).split('\n');
          buffer = lines.pop();
          for (const line of lines) receive(line);
        }
      } catch { /* A dropped transport never starts a data polling loop. */ }
      finally {
        controller.abort();
        transport = null;
        state(false);
        if (!suspended && !stopped && !document.hidden && navigator.onLine) {
          reconnect = setTimeout(connect, delay + Math.random() * 500);
          delay = Math.min(60000, delay * 2);
        }
      }
    }
    if (inbox.dataset.live) {
      window.addEventListener('online', connect);
      window.addEventListener('pagehide', () => { suspended = true; transport?.abort(); });
      window.addEventListener('pageshow', e => { if (e.persisted) { suspended = false; connect(); } });
      document.addEventListener('visibilitychange', () => { if (!document.hidden && !transport) connect(); });
      connect();
    }
  }

  const invite = $('#createUserForm');
  if (invite) {
    const email = $('#staffEmail', invite);
    const feedback = $('#staffInviteError', invite);
    const submit = $('#createUserSubmit', invite);
    const clearError = () => {
      email.classList.remove('is-invalid');
      email.removeAttribute('aria-invalid');
      feedback.textContent = '';
    };
    email.addEventListener('input', clearError);
    invite.addEventListener('submit', async event => {
      event.preventDefault();
      if (submit.disabled) return;
      clearError();
      const fields = new FormData(invite);
      const payload = {email:fields.get('email'), full_name:fields.get('full_name'),
        role_id:fields.get('role_id'), outlet_ids:fields.getAll('outlet_ids')};
      if (!payload.outlet_ids.length) return app.toast('Select at least one outlet.', 'warning');
      submit.disabled = true;
      try {
        const response = await window.versabillVerification.retry(() => fetch(invite.action, {
          method:'POST', credentials:'same-origin', headers:{'Content-Type':'application/json',
            'X-CSRFToken':csrfToken() || fields.get('csrfmiddlewaretoken')},
          body:JSON.stringify(payload)
        }));
        const result = await response.json();
        if (response.ok && result.ok) { window.location.reload(); return; }
        if (result.field === 'email') {
          feedback.textContent = result.error;
          email.classList.add('is-invalid');
          email.setAttribute('aria-invalid', 'true');
          email.focus();
        } else app.toast(result.error || 'Unable to invite this member.', 'warning');
      } catch {
        app.toast('Invitation could not be confirmed. Check Users before retrying.', 'warning');
      } finally {
        submit.disabled = false;
      }
    });
  }
  
  $$('[data-copy-value]').forEach(button => button.addEventListener('click', async () => {
    const value = button.dataset.copyValue;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        try {
          await navigator.clipboard.writeText(value);
          app.toast('Organisation ID copied.');
          return;
        } catch {
          // Some mobile browsers expose the API but deny clipboard access.
        }
      }
      const field = document.createElement('textarea');
      field.value = value;
      field.setAttribute('readonly', '');
      field.style.cssText = 'position:fixed;top:0;left:0;width:1px;height:1px;opacity:0';
      document.body.appendChild(field);
      field.focus({ preventScroll: true });
      field.select();
      field.setSelectionRange(0, field.value.length);
      let copied = false;
      try { copied = document.execCommand('copy'); } finally { field.remove(); }
      if (!copied) throw new Error('Copy unavailable');
      app.toast('Organisation ID copied.');
    } catch {
      window.prompt('Copy your organisation ID:', value);
    }
  }));
  $$('[data-outlet-switch], [data-organisation-switch]').forEach(button => button.addEventListener('click', async () => {
    try {
      const response = await fetch('/main/switch-outlet/', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
        body: JSON.stringify(button.hasAttribute('data-organisation-switch') ? { scope: 'organisation' } : { outlet_id: button.dataset.outletSwitch }),
      });
      const payload = await response.json();
      if (!response.ok || !payload.ok) throw new Error(payload.error || 'Unable to switch outlet.');
      window.location.assign(button.dataset.switchNext || payload.redirect_url || window.location.href);
    } catch (error) {
      app.toast(error.message || 'Unable to switch outlet.', 'warning');
    }
  }));

  // Generic table search: add data-table-search="#tableId" to an input.
  $$('[data-table-search]').forEach(input => {
    input.addEventListener('input', () => {
      const table = $(input.dataset.tableSearch);
      if (!table) return;
      const query = input.value.trim().toLocaleLowerCase();
      $$('tbody tr', table).forEach(row => {
        row.hidden = !row.textContent.toLocaleLowerCase().includes(query);
      });
    });
  });

  // Reusable create/edit modal fields for demo UI actions.
  const modalFields = {
    category: { title: 'Add category', fields: [['Category name', 'text', 'e.g. Small plates'], ['Display order', 'number', '1'], ['Description', 'text', 'Short description']] },
    item: { title: 'Add menu item', fields: [['Item name', 'text', 'e.g. Truffle mushroom pizza'], ['Price (₹)', 'number', '0'], ['Category', 'text', 'Choose category'], ['SKU / code', 'text', 'Optional']] },
    addon: { title: 'Create add-on group', fields: [['Group name', 'text', 'e.g. Extra toppings'], ['Selection type', 'text', 'Single / multiple'], ['Minimum selections', 'number', '0'], ['Maximum selections', 'number', '1']] },
    coupon: { title: 'Create coupon', fields: [['Coupon code', 'text', 'e.g. WELCOME10'], ['Discount (%)', 'number', '10'], ['Valid until', 'date', ''], ['Minimum order value (₹)', 'number', '0']] },
    reservation: { title: 'New reservation', fields: [['Guest name', 'text', 'Guest full name'], ['Mobile number', 'tel', '+91'], ['Date', 'date', ''], ['Time', 'time', ''], ['Guests', 'number', '2']] },
    table: { title: 'Add table', fields: [['Table name / number', 'text', 'e.g. T-13'], ['Section', 'text', 'Main dining'], ['Capacity', 'number', '4']] },
    customer: { title: 'Add customer', fields: [['Customer name', 'text', 'Full name'], ['Mobile number', 'tel', '+91'], ['Email', 'email', 'name@example.com'], ['Birthday', 'date', '']] },
    invoice: { title: 'Create invoice', fields: [['Customer / business', 'text', 'Customer name'], ['Invoice date', 'date', ''], ['Due date', 'date', ''], ['Amount (₹)', 'number', '0']] },
    user: { title: 'Invite team member', fields: [['Full name', 'text', 'Team member name'], ['Mobile number', 'tel', '+91'], ['Role', 'text', 'Cashier / manager']] },
    tax: { title: 'Add tax rate', fields: [['Tax name', 'text', 'e.g. GST'], ['Rate (%)', 'number', '5'], ['Tax type', 'text', 'Inclusive / exclusive']] },
    payment: { title: 'Add payment type', fields: [['Payment method', 'text', 'e.g. UPI'], ['Provider / label', 'text', 'Optional'], ['Settlement account', 'text', 'Optional']] },
    zone: { title: 'Add delivery zone', fields: [['Zone name', 'text', 'e.g. Central Kolkata'], ['Delivery fee (₹)', 'number', '0'], ['Minimum order (₹)', 'number', '0'], ['Estimated time (min)', 'number', '30']] }
  };

  let activeModalType = '';
  const modalElement = $('#actionModal');
  const modal = modalElement && window.bootstrap?.Modal ? bootstrap.Modal.getOrCreateInstance(modalElement) : null;
  const modalTitle = $('#actionModalTitle');
  const modalBody = $('#actionModalBody');
  const renderModal = (type) => {
    const config = modalFields[type];
    if (!config || !modalBody || !modalTitle) return;
    activeModalType = type;
    modalTitle.textContent = config.title;
    modalBody.innerHTML = `<form id="genericActionForm" class="row g-3">${config.fields.map(([label, kind, placeholder], index) => `
      <div class="col-${config.fields.length > 3 ? '12' : '12'}">
        <label class="form-label" for="actionField${index}">${label}</label>
        <input class="form-control" id="actionField${index}" name="field${index}" type="${kind}" placeholder="${placeholder}" ${index === 0 ? 'required' : ''}>
      </div>`).join('')}</form>`;
    modal?.show();
  };
  $$('[data-open-modal]').forEach(button => button.addEventListener('click', () => renderModal(button.dataset.openModal)));
  $('#actionModalSave')?.addEventListener('click', () => {
    const form = $('#genericActionForm');
    if (form && !form.reportValidity()) return;
    const label = modalFields[activeModalType]?.title?.replace(/^(Add|Create|New|Invite)\s+/i, '') || 'record';
    modal?.hide();
    app.toast(`${label} saved in this demo.`);
    form?.reset();
  });

  // Generic table row actions give each demo page visible feedback.
  document.addEventListener('click', event => {
    const action = event.target.closest('[data-row-action]');
    if (action) app.toast(`${action.dataset.rowAction}: demo action selected.`, 'warning');
  });

  // Shared demo actions for controls that would call backend services in production.
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-demo-action]');
    if (!button) return;
    const action = button.dataset.demoAction;
    if (action === 'clear-cart' || (document.body.dataset.page === 'pos' && ['hold-order', 'customer', 'order-note'].includes(action))) return; // POS module owns ticket actions.
    const messages = {
      logout: 'Sign-out is a demo action. Connect your authentication service.',
      export: 'Your demo export is ready to be connected to a report endpoint.',
      filter: 'Filters are available in the full POS application.',
      customer: 'Customer selection is ready to connect to the customer directory.',
      'order-note': 'Order note editor opened in demo mode.',
      'hold-order': 'Ticket held locally for this demo.',
      'save-settings': 'Settings saved in demo mode.',
      reconcile: 'Payment reconciliation preview refreshed.',
      'test-print': 'Print preview is ready. Connect a receipt printer to print.',
      'reset-permissions': 'Demo permissions reset to the sample role.',
      'save-permissions': 'Role permissions saved in demo mode.',
      refresh: 'Kitchen board refreshed.',
      'table-details': 'Table details opened in demo mode.',
      'schedule-report': 'Report scheduled in demo mode.',
      'report-filter': 'Report filters updated.'
    };
    app.toast(messages[action] || 'This control is ready to connect to your application logic.', 'warning');
  });

  // Status filters used on Orders. Rows use their visible status badge as source.
  $$('[data-filter-table]').forEach(button => {
    button.addEventListener('click', () => {
      const filter = button.dataset.filterTable.toLocaleLowerCase();
      const table = $('#ordersTable');
      if (!table) return;
      $$('[data-filter-table]').forEach(item => item.classList.toggle('active', item === button));
      $$('tbody tr', table).forEach(row => {
        const text = row.querySelector('td:nth-child(5)')?.textContent.trim().toLocaleLowerCase() || '';
        row.hidden = filter !== 'all' && !text.includes(filter);
      });
    });
  });

  // Kitchen action moves a ticket to the next service stage and updates its badge.
  $$('[data-kitchen-next]').forEach(button => {
    button.addEventListener('click', () => {
      const next = button.dataset.kitchenNext;
      const ticket = button.closest('.kitchen-ticket');
      if (!ticket) return;
      const badge = ticket.querySelector('.badge-soft');
      const stages = {
        new: { label: 'Preparing', next: 'prep', text: 'Mark ready', tone: 'warning' },
        prep: { label: 'Ready', next: 'ready', text: 'Mark served', tone: 'success' },
        ready: { label: 'Served', next: '', text: 'Completed', tone: 'info' }
      };
      const stage = stages[next];
      if (!stage) return;
      if (badge) {
        badge.textContent = stage.label;
        badge.className = `badge-soft ${stage.tone}`;
      }
      if (stage.next) {
        button.dataset.kitchenNext = stage.next;
        button.textContent = stage.text;
      } else {
        button.disabled = true;
        button.textContent = stage.text;
        ticket.classList.add('ticket-complete');
      }
      app.toast(`Ticket updated: ${stage.label.toLowerCase()}.`);
    });
  });

  // Table floor-plan selection.
  $$('[data-table-seat]').forEach(button => {
    button.addEventListener('click', () => {
      const selected = button.dataset.tableSeat;
      $$('.floor-table').forEach(table => table.classList.toggle('selected', table === button));
      const name = $('#selectedTableName');
      const status = $('#selectedTableStatus');
      const tableNumber = button.querySelector('b')?.textContent || `Table ${selected}`;
      const tableStatus = button.querySelector('small')?.textContent || 'Available';
      if (name) name.textContent = tableNumber;
      if (status) status.textContent = tableStatus;
    });
  });

  // Report / dashboard range selector is consumed by pages.js.
  $$('[data-chart-range]').forEach(button => button.addEventListener('click', () => {
    $$('[data-chart-range]').forEach(item => item.classList.toggle('active', item === button));
    app.updateSalesChart?.(Number(button.dataset.chartRange));
  }));

  // Keyboard shortcuts: Cmd/Ctrl+K focuses the POS search when present.
  document.addEventListener('keydown', event => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
      const search = $('#productSearch');
      if (search) {
        event.preventDefault();
        search.focus();
      }
    }
    if (event.key === 'Escape') closeSidebar();
  });


  // -------------------------------------------------------
  // TEAM MANAGEMENT: EDIT ROLE / OUTLET ASSIGNMENTS
  // -------------------------------------------------------

  const editUserForm = $('#editUserForm');
  const editUserModalElement = $('#editUserModal');

  const editUserModal = editUserModalElement && window.bootstrap?.Modal
    ? bootstrap.Modal.getOrCreateInstance(editUserModalElement)
    : null;

  const getCsrf = () => (
    csrfToken() || editUserForm?.querySelector('[name="csrfmiddlewaretoken"]')?.value
  );

  // Open the edit modal and populate the member's current details.
  $$('[data-edit-member]').forEach(button => {
    button.addEventListener('click', () => {
      const memberId = button.dataset.memberId;
      const memberName = button.dataset.memberName;
      const roleId = button.dataset.memberRole;
      const outletIds = (button.dataset.memberOutlets || '')
        .split(',')
        .filter(Boolean);

      $('#editMemberId').value = memberId;
      $('#editMemberName').textContent = memberName;
      $('#editMemberRole').value = roleId;

      $$('input[name="edit_outlet_ids"]', editUserForm).forEach(input => {
        input.checked = outletIds.includes(input.value);
      });

      editUserForm.dataset.updateUrl = button.dataset.updateUrl;
      editUserModal?.show();
    });
  });

  // Save role and outlet changes.
  editUserForm?.addEventListener('submit', async event => {
    event.preventDefault();

    const memberId = $('#editMemberId').value;
    const roleId = $('#editMemberRole').value;
    const outletIds = $$(
      'input[name="edit_outlet_ids"]:checked',
      editUserForm
    ).map(input => input.value);

    if (!roleId) {
      app.toast('Please select a role.', 'warning');
      return;
    }

    if (!outletIds.length) {
      app.toast('Select at least one outlet.', 'warning');
      return;
    }

    const submitButton = $('#editUserSubmit');
    const originalText = submitButton.innerHTML;

    submitButton.disabled = true;
    submitButton.textContent = 'Saving...';

    try {
      const response = await window.versabillVerification.retry(() => fetch(editUserForm.dataset.updateUrl, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': getCsrf()
        },
        body: JSON.stringify({
          role_id: roleId,
          outlet_ids: outletIds
        })
      }));

      const result = await response.json();

      if (!response.ok || !result.ok) {
        throw new Error(result.error || 'Unable to update team member.');
      }

      window.location.reload();

    } catch (error) {
      app.toast(error.message || 'Unable to save changes.', 'warning');
      submitButton.disabled = false;
      submitButton.innerHTML = originalText;
    }
  });

  // -------------------------------------------------------
  // TEAM MANAGEMENT: DEACTIVATE / REACTIVATE ACCESS
  // -------------------------------------------------------

  $$('[data-toggle-access]').forEach(button => {
    button.addEventListener('click', async () => {
      const memberId = button.dataset.memberId;
      const activate = button.dataset.active === 'true';

      const confirmation = activate
        ? 'Reactivate this team member’s access in the selected outlet?'
        : 'Deactivate this team member’s access in the selected outlet? Their access to other outlets will remain unchanged.';
      if (!window.confirm(confirmation)) return;

      const originalText = button.innerHTML;
      button.disabled = true;
      button.textContent = activate ? 'Reactivating...' : 'Deactivating...';

      try {
        const response = await window.versabillVerification.retry(() => fetch(button.dataset.accessUrl, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': getCsrf()
          },
          body: JSON.stringify({ active: activate })
        }));

        const result = await response.json();

        if (!response.ok || !result.ok) {
          throw new Error(result.error || 'Unable to update member access.');
        }

        window.location.reload();

      } catch (error) {
        app.toast(error.message || 'Unable to update member access.', 'warning');
        button.disabled = false;
        button.innerHTML = originalText;
      }
    });
  });

  const kitchen = $('[data-kitchen]');
  if (kitchen) {
    const sound = $('[data-kitchen-sound]', kitchen);
    const refresh = $('[data-kitchen-refresh]', kitchen);
    const feedback = $('[data-kitchen-feedback]', kitchen);
    const description = feedback.textContent;
    let queue = $('[data-kitchen-queue]', kitchen);
    let newest = BigInt(queue.dataset.latestTicket);
    let timer, pending, audio;
    let dirty = false;
    let submitting = false;
    let muted = false;

    function announce(message) {
      const text = message || description;
      if (feedback.textContent !== text) feedback.textContent = text;
    }

    // A suspended context is awaiting browser permission, not a staff mute.
    const Audio = window.AudioContext || window.webkitAudioContext;
    const notice = $('[data-kitchen-notice]', kitchen);
    const unlock = $('[data-kitchen-unlock]', kitchen);
    function soundState(failed = false) {
      const running = audio?.state === 'running';
      const blocked = !muted && !running;
      sound.hidden = blocked;
      sound.setAttribute('aria-pressed', String(!muted && running));
      $('i', sound).className = muted ? 'bi bi-volume-mute' : 'bi bi-volume-up';
      $('span', sound).textContent = muted ? 'Sound off' : 'Sound on';
      notice.hidden = !blocked;
      if (blocked) {
        unlock.hidden = !Audio;
        $('span', notice).textContent = !Audio ? 'This browser does not support KOT sounds.'
          : failed ? 'Check your browser’s sound settings and try again.'
          : 'Your browser needs a tap to play new KOT alerts.';
      }
    }
    function enableSound(gesture) {
      muted = false;
      try {
        if (!audio || audio.state === 'closed') {
          audio = new Audio();
          audio.onstatechange = () => soundState();
        }
        // resume() may stay pending until a gesture. Never block queue refreshes.
        if (gesture && audio.state !== 'running') {
          audio.resume().then(() => soundState(), () => soundState(true));
        }
        soundState();
      } catch {
        soundState(true);
      }
    }
    if (Audio) {
      enableSound(false);
      unlock.addEventListener('click', () => enableSound(true));
      sound.addEventListener('click', () => {
        if (muted || audio?.state !== 'running') return enableSound(true);
        muted = true;
        audio.onstatechange = null;
        audio.close().catch(() => {});
        audio = null;
        soundState();
      });
    } else {
      soundState();
    }

    function chime(start) {
      for (const [offset, frequency] of [[0, 740], [0.18, 988]]) {
        const tone = audio.createOscillator();
        const volume = audio.createGain();
        const at = start + offset;
        tone.frequency.value = frequency;
        volume.gain.setValueAtTime(0, at);
        volume.gain.linearRampToValueAtTime(0.22, at + 0.012);
        volume.gain.exponentialRampToValueAtTime(0.0001, at + 0.34);
        tone.connect(volume).connect(audio.destination);
        tone.start(at);
        tone.stop(at + 0.35);
      }
    }

    function changed() {
      dirty = true;
      if (document.hidden || pending || submitting || timer) return;
      timer = setTimeout(() => { timer = null; refreshQueue(); }, 120);
    }
    document.addEventListener('minty:kitchen', changed);
    const offline = 'Live updates paused. Use Refresh to check tickets.';
    document.addEventListener('minty:connection', () => {
      if (!connected) announce(offline);
      else if (feedback.textContent === offline) announce();
    });
    if (!inbox?.dataset.live) announce(offline);

    function showQueue(next, navigating) {
      const focused = document.activeElement;
      const restore = queue.contains(focused);
      let target;
      if (!navigating) {
        const previous = new Map($$('[data-ticket-id]', queue).map(row => [row.dataset.ticketId, row]));
        for (const row of $$('[data-ticket-id]', next)) {
          const old = previous.get(row.dataset.ticketId);
          if (!old) continue;
          if ($('details[open]', old)) $('details', row).open = true;
          if (old.contains(focused)) target = $(focused.tagName, row);
        }
      }
      const y = window.scrollY;
      queue.replaceWith(next);
      queue = next;
      refresh.href = next.dataset.queueUrl;
      if (navigating) history.replaceState(history.state, '', refresh.href);
      if (restore) (target || $('[aria-current="page"]', next))?.focus({preventScroll: true});
      if (!navigating && Math.abs(window.scrollY - y) > 1) window.scrollTo({top:y, behavior:'instant'});
    }

    // Only one queue read may update the page. A staff action supersedes an in-flight read.
    function cancelRead() {
      clearTimeout(timer);
      timer = null;
      pending?.abort();
      pending = null;
    }

    async function refreshQueue(destination, message = '') {
      if (document.hidden || submitting) return;
      cancelRead();
      dirty = false;
      const controller = new AbortController();
      pending = controller;
      const timeout = setTimeout(() => controller.abort(), 10000);
      const url = new URL(destination || queue.dataset.queueUrl, location.href);
      url.searchParams.set('fragment', 'queue');
      url.searchParams.set('outlet', queue.dataset.outlet);
      url.searchParams.set('after', newest.toString());
      try {
        const response = await fetch(url, {
          cache: 'no-store', redirect: 'error', signal: controller.signal,
          headers: {'If-None-Match': queue.dataset.queueTag},
        });
        if (response.status !== 304) {
          if (!response.ok) throw new Error('Queue unavailable.');
          const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
          const next = $('[data-kitchen-queue]', doc);
          if (!next || next.dataset.outlet !== queue.dataset.outlet) throw new Error('Outlet changed.');
          if (pending !== controller) return;
          const latest = BigInt(next.dataset.latestTicket);
          showQueue(next, Boolean(destination));
          // Compare identities, not counts. Serving the newest KOT must never reset this mark.
          if (latest > newest) {
            newest = latest;
            const arrivals = Number(response.headers.get('X-Kitchen-Arrivals')) || 1;
            message = arrivals === 1 ? 'New kitchen ticket received.' : `${arrivals} new kitchen tickets received.`;
            // Keep even a large catch-up batch under two seconds of audio.
            if (!muted && audio?.state === 'running') {
              for (let i = 0; i < Math.min(arrivals, 3); i++) chime(audio.currentTime + i * 0.65);
            }
          }
        }
        if (pending !== controller) return;
        announce(message || (connected ? description : offline));
      } catch {
        if (pending !== controller) return;
        announce('Could not load tickets. Use Refresh to try again.');
      } finally {
        clearTimeout(timeout);
        if (pending === controller) {
          pending = null;
          if (dirty) changed();
        }
      }
    }

    kitchen.addEventListener('click', event => {
      const link = event.target.closest('[data-kitchen-refresh], .kt-stages a, .kt-pager a');
      if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      refreshQueue(link === refresh ? undefined : link.href);
    });
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && dirty) changed();
    });

    kitchen.addEventListener('submit', async event => {
      const form = event.target.closest('[data-kitchen-advance]');
      if (!form) return;
      event.preventDefault();
      if (submitting) return;
      submitting = true;
      cancelRead();
      const button = $('button', form);
      button.disabled = true;
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 12000);
      let message, advanced = false;
      try {
        const response = await fetch(form.action, {
          method: 'POST', body: new FormData(form), headers: {Accept:'application/json'},
          redirect: 'error', signal: controller.signal,
        });
        if (!response.ok && response.status !== 409) throw new Error('Update failed.');
        advanced = response.ok;
        message = advanced ? 'Ticket updated.' : 'This ticket has already moved.';
      } catch {
        message = 'Update could not be confirmed. Check the ticket before retrying.';
      } finally {
        clearTimeout(timeout);
        submitting = false;
      }
      if (!connected || !advanced) {
        if (document.hidden) changed();
        else await refreshQueue(undefined, message);
      } else {
        announce(message);
        if (dirty) changed();
      }
      button.disabled = false;
    });

  }
})();
