/* StoryZenic Digital ERP — Shell, Command Palette, Theme Sync, Toasts & CSRF Fetch */
(function () {
  var I = {
    back: '<path d="M19 12H5M12 19l-7-7 7-7"/>',
    menu: '<path d="M3 6h18M3 12h18M3 18h18"/>',
    chev: '<path d="M15 18l-6-6 6-6"/>',
    logout: '<path d="M9 21H5a2 2 0 01-2-2V5a2 2 0 012-2h4M16 17l5-5-5-5M21 12H9"/>',
    home: '<path d="M3 11l9-8 9 8v10a1 1 0 01-1 1h-5v-7H9v7H4a1 1 0 01-1-1z"/>',
    grid: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
    film: '<rect x="2" y="2" width="20" height="20" rx="2.18"/><path d="M7 2v20M17 2v20M2 12h20M2 7h5M2 17h5M17 17h5M17 7h5"/>',
    briefcase: '<rect x="2" y="7" width="20" height="14" rx="2"/><path d="M16 21V5a2 2 0 00-2-2h-4a2 2 0 00-2 2v16"/>',
    book: '<path d="M4 19.5A2.5 2.5 0 016.5 17H20V3H6.5A2.5 2.5 0 004 5.5z"/><path d="M20 17v4H6.5a2.5 2.5 0 010-5"/>',
    card: '<rect x="2" y="5" width="20" height="14" rx="2"/><path d="M2 10h20"/>',
    chart: '<path d="M18 20V10M12 20V4M6 20v-6"/>',
    users: '<path d="M17 21v-2a4 4 0 00-4-4H5a4 4 0 00-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 00-3-3.9M16 3.1a4 4 0 010 7.8"/>',
    clock: '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>',
    shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    file: '<path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><path d="M14 2v6h6M16 13H8M16 17H8"/>',
    monitor: '<rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8M12 17v4"/>',
    bell: '<path d="M18 8A6 6 0 006 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 01-3.46 0"/>',
    search: '<circle cx="11" cy="11" r="8"/><path d="M21 21l-4.3-4.3"/>',
    calendar: '<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>',
    settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 00.33 1.82l.06.06a2 2 0 01-2.83 2.83l-.06-.06a1.65 1.65 0 00-1.82-.33 1.65 1.65 0 00-1 1.51V21a2 2 0 01-4 0v-.09A1.65 1.65 0 009 19.4a1.65 1.65 0 00-1.82.33l-.06.06a2 2 0 01-2.83-2.83l.06-.06a1.65 1.65 0 00.33-1.82 1.65 1.65 0 00-1.51-1H3a2 2 0 010-4h.09A1.65 1.65 0 004.6 9a1.65 1.65 0 00-.33-1.82l-.06-.06a2 2 0 012.83-2.83l.06.06a1.65 1.65 0 001.82.33H9a1.65 1.65 0 001-1.51V3a2 2 0 014 0v.09a1.65 1.65 0 001 1.51 1.65 1.65 0 001.82-.33l.06-.06a2 2 0 012.83 2.83l-.06.06a1.65 1.65 0 00-.33 1.82V9a1.65 1.65 0 001.51 1H21a2 2 0 010 4h-.09a1.65 1.65 0 00-1.51 1z"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    chevDown: '<path d="M6 9l6 6 6-6"/>',
    sun: '<circle cx="12" cy="12" r="5"/><path d="M12 1v2M12 21v2M4.22 4.22l1.42 1.42M18.36 18.36l1.42 1.42M1 12h2M21 12h2M4.22 19.78l1.42-1.42M18.36 5.64l1.42-1.42"/>',
    moon: '<path d="M21 12.79A9 9 0 1111.21 3 7 7 0 0021 12.79z"/>'
  };

  var GROUP_MAP = {
    'Core': 'Home',
    'Home': 'Home',
    'Analytics': 'Analytics',
    'Production': 'Production',
    'Growth': 'Growth',
    'People': 'People',
    'Finance': 'Finance',
    'Operations': 'Operations',
    'System': 'System'
  };
  var GROUP_ORDER = ['Home', 'Production', 'Growth', 'People', 'Finance', 'Operations', 'Analytics', 'System'];
  var NAV_CACHE = [];

  function svg(name, sz) {
    return '<svg width="' + (sz || 17) + '" height="' + (sz || 17) + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' + (I[name] || I.grid) + '</svg>';
  }
  window.szIconSvg = svg;

  window.szCopyCode = function (btn) {
    var wrap = btn && btn.closest('.sz-code-wrap');
    var code = wrap && wrap.querySelector('pre code');
    if (!code) return;
    var text = code.textContent || '';
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        btn.textContent = 'Copied';
        setTimeout(function () { btn.textContent = 'Copy'; }, 1400);
      }).catch(function () {});
    }
  };
  document.addEventListener('click', function (ev) {
    var copyBtn = ev.target && ev.target.closest && ev.target.closest('.sz-code-copy');
    if (copyBtn) window.szCopyCode(copyBtn);
  });

  function esc(t) {
    var d = document.createElement('div');
    d.textContent = t == null ? '' : String(t);
    return d.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  window.szEsc = esc;

  function csrfToken() {
    var m = document.querySelector('meta[name="csrf-token"]');
    return m ? m.getAttribute('content') : '';
  }

  window.szToast = function (msg, levelOrErr) {
    var stack = document.getElementById('sz-toast-stack');
    if (!stack) {
      stack = document.createElement('div');
      stack.id = 'sz-toast-stack';
      stack.className = 'sz-toast-stack';
      document.body.appendChild(stack);
    }
    var cls = levelOrErr === true || levelOrErr === 'error' ? 'err' : (levelOrErr === 'warn' ? 'warn' : '');
    var item = document.createElement('div');
    item.className = 'sz-toast-item ' + cls;
    item.innerHTML = '<span>' + esc(msg) + '</span><button type="button" aria-label="Dismiss" style="all:unset;cursor:pointer;opacity:.65;font-size:15px;">&times;</button>';
    item.querySelector('button').onclick = function () { item.remove(); };
    stack.appendChild(item);
    setTimeout(function () { if (item.parentNode) item.remove(); }, 3400);
  };

  var szInflight = {};
  function szNewKey() {
    if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID();
    return Date.now().toString(36) + Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2);
  }

  function szWithReauth(send) {
    return send().then(function (resp) {
      if (resp.status !== 403) return resp;
      return resp.clone().json().then(function (j) {
        if (!j || !j.reauth_required) return resp;
        var pw = window.prompt('This action needs a recent sign-in check. Confirm your password:');
        if (!pw) return resp;
        var code = '';
        if (j.totp_required) {
          code = window.prompt('Enter your current 6-digit authenticator code:');
          if (!code) return resp;
        }
        return fetch('/api/auth/reauth', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken() },
          body: JSON.stringify({ current_password: pw, code: code })
        }).then(function (r) {
          if (r.ok) return send();
          return r.json().then(function (e) {
            if (window.szToast) window.szToast(e.error || 'Re-authentication failed', 'error');
            return resp;
          });
        });
      }).catch(function () { return resp; });
    });
  }

  window.szFetch = function (url, opts) {
    opts = opts || {};
    var headers = Object.assign({}, opts.headers || {});
    var method = (opts.method || 'GET').toUpperCase();
    var money = false;
    if (method !== 'GET' && method !== 'HEAD') {
      headers['X-CSRF-Token'] = csrfToken();
      if (opts.body && !(opts.body instanceof FormData) && !headers['Content-Type']) {
        headers['Content-Type'] = 'application/json';
      }
      money = typeof opts.body === 'string' && /^\/(accounting|payroll|vendors)\/api\//.test(String(url));
    }
    if (!money) {
      var send = function () { return fetch(url, Object.assign({ credentials: 'same-origin' }, opts, { headers: headers })); };
      return method === 'GET' || method === 'HEAD' ? send() : szWithReauth(send);
    }
    var sig = method + ' ' + url + ' ' + opts.body;
    if (!szInflight[sig]) {
      if (!headers['Idempotency-Key']) headers['Idempotency-Key'] = szNewKey();
      var base = fetch(url, Object.assign({ credentials: 'same-origin' }, opts, { headers: headers }));
      szInflight[sig] = base;
      var release = function () { delete szInflight[sig]; };
      base.then(release, release);
    }
    return szInflight[sig].then(function (resp) { return resp.clone(); });
  };

  function store(k, v) {
    try {
      if (v === undefined) return localStorage.getItem(k);
      localStorage.setItem(k, v);
    } catch (e) {}
    return null;
  }

  function applyTheme(next) {
    document.documentElement.dataset.theme = next;
    store('sz-theme', next);
    document.cookie = 'theme=' + next + ';path=/;max-age=31536000;SameSite=Lax';
    window.dispatchEvent(new CustomEvent('sz:theme-change', { detail: { theme: next } }));
  }

  function boot() {
    var stored = store('sz-theme');
    var m = document.cookie.match(/(?:^|; )theme=(dark|light)/);
    var active = stored === 'light' || stored === 'dark' ? stored : (m ? m[1] : 'dark');
    document.documentElement.dataset.theme = active;
    document.body.classList.add('br-page');

    var h = document.getElementById('br-header');
    if (!h) return;

    var title = h.dataset.title || 'STORYZENIC DIGITAL';
    var sub = h.dataset.sub || 'STUDIO ERP · ASIA/DHAKA';
    var back = h.dataset.back || 'none';

    h.className = 'br-header';
    h.innerHTML =
      '<div class="br-header-left">' +
        '<button class="br-iconbtn br-burger" type="button" id="br-burger" aria-label="Menu" title="Menu">' + svg('menu') + '</button>' +
        (back === 'none' ? '' : '<a href="' + esc(back) + '" class="br-iconbtn" aria-label="Back" title="Back">' + svg('back') + '</a>') +
        '<div style="min-width:0;">' +
          '<div class="sz-crumb" id="sz-crumb"><a href="/" style="color:var(--text-muted);text-decoration:none;">StoryZenic</a><span class="sz-crumb-sep">/</span><h1 class="br-title" style="display:inline;margin:0;font-size:inherit;font-weight:700;">' + esc(title) + '</h1></div>' +
          '<div class="br-sub">' + esc(sub) + '</div>' +
        '</div>' +
      '</div>' +
      '<div class="br-header-right">' +
        '<span class="sz-clock-pill" id="sz-dhaka-clock" title="Studio Time (Asia/Dhaka)">--:-- BST</span>' +
        '<button type="button" class="sz-cmd-pill" id="sz-cmd-open" title="Search or jump (Ctrl+K)">' + svg('search', 14) + '<span>Search or jump…</span><kbd>Ctrl K</kbd></button>' +
        '<div class="br-menu" id="sz-create-wrap">' +
          '<button class="br-pill" type="button" id="sz-create-btn" aria-label="New quick create" title="Quick create">' + svg('plus', 14) + '<span>New</span>' + svg('chevDown', 12) + '</button>' +
          '<div class="br-menu-pop" id="sz-create-pop" style="width:230px;"><div class="sz-drop-hdr">Quick Create</div><div id="sz-create-list"></div></div>' +
        '</div>' +
        '<div class="br-menu" id="br-notif-wrap">' +
          '<button class="br-iconbtn" type="button" id="br-notif-btn" aria-label="Notifications" title="Notifications">' + svg('bell') + '<span class="br-notif-dot" id="br-notif-dot" aria-hidden="true">0</span></button>' +
          '<div class="br-menu-pop" id="br-notif-pop" style="width:320px;max-height:70vh;overflow-y:auto;"><div style="font-size:12px;color:var(--text-muted);padding:6px;">Loading alerts…</div></div>' +
        '</div>' +
        '<div class="br-menu" id="sz-user-wrap">' +
          '<button class="br-user" type="button" id="sz-user-btn" style="cursor:pointer;display:inline-flex;align-items:center;gap:6px;"><span id="br-user">Account</span>' + svg('chevDown', 12) + '</button>' +
          '<div class="br-menu-pop" id="sz-user-pop" style="width:225px;">' +
            '<div class="sz-drop-hdr" id="sz-user-role">Workspace Member</div>' +
            '<a class="sz-drop-item" href="/admin"><span>My Profile &amp; Security</span></a>' +
            '<a class="sz-drop-item" href="/people"><span>People Directory</span></a>' +
            '<a class="sz-drop-item" href="/calendar"><span>Master Calendar</span></a>' +
            '<a class="sz-drop-item" id="sz-user-settings-link" href="/settings" style="display:none;"><span>System Settings</span></a>' +
            '<button class="sz-drop-item" type="button" id="sz-density-toggle"><span>Toggle Density (Compact)</span></button>' +
            '<button class="sz-drop-item" type="button" data-click="openSzCommand()"><span>Command Palette</span><kbd style="font-size:10px;opacity:.7;">Ctrl+K</kbd></button>' +
            '<button class="sz-drop-item" type="button" id="br-theme"><span>Toggle Light / Dark</span></button>' +
            '<div class="sz-drop-div"></div>' +
            '<form method="POST" action="/logout" style="margin:0;"><input type="hidden" name="csrf_token" value="' + esc(csrfToken()) + '"><button class="sz-drop-item" type="submit" style="width:100%;color:var(--br-out);"><span>Sign Out</span>' + svg('logout', 14) + '</button></form>' +
          '</div>' +
        '</div>' +
      '</div>';

    function updateClock() {
      var el = document.getElementById('sz-dhaka-clock');
      if (!el) return;
      try {
        var fmt = new Intl.DateTimeFormat('en-GB', { timeZone: 'Asia/Dhaka', hour: '2-digit', minute: '2-digit', hour12: true });
        el.textContent = fmt.format(new Date()) + ' BST';
      } catch (e) { el.textContent = 'BST'; }
    }
    updateClock();
    setInterval(updateClock, 20000);

    document.getElementById('br-theme').onclick = function () {
      var cur = document.documentElement.dataset.theme === 'light' ? 'light' : 'dark';
      var nxt = cur === 'dark' ? 'light' : 'dark';
      applyTheme(nxt);
      window.szFetch('/api/theme', { method: 'POST' }).catch(function () {});
    };

    var densBtn = document.getElementById('sz-density-toggle');
    var storedDens = store('sz-density') || 'comfortable';
    document.documentElement.dataset.density = storedDens;
    if (densBtn) {
      densBtn.onclick = function () {
        var curD = document.documentElement.dataset.density === 'compact' ? 'compact' : 'comfortable';
        var nxtD = curD === 'compact' ? 'comfortable' : 'compact';
        document.documentElement.dataset.density = nxtD;
        store('sz-density', nxtD);
      };
    }

    var notifWrap = document.getElementById('br-notif-wrap');
    var createWrap = document.getElementById('sz-create-wrap');
    var userWrap = document.getElementById('sz-user-wrap');
    document.getElementById('br-notif-btn').onclick = function (e) {
      e.stopPropagation();
      createWrap.classList.remove('open');
      userWrap.classList.remove('open');
      if (notifWrap.classList.toggle('open')) loadNotifications();
    };
    document.getElementById('sz-create-btn').onclick = function (e) {
      e.stopPropagation();
      notifWrap.classList.remove('open');
      userWrap.classList.remove('open');
      createWrap.classList.toggle('open');
    };
    document.getElementById('sz-user-btn').onclick = function (e) {
      e.stopPropagation();
      notifWrap.classList.remove('open');
      createWrap.classList.remove('open');
      userWrap.classList.toggle('open');
    };
    document.addEventListener('click', function (e) {
      if (!notifWrap.contains(e.target)) notifWrap.classList.remove('open');
      if (!createWrap.contains(e.target)) createWrap.classList.remove('open');
      if (!userWrap.contains(e.target)) userWrap.classList.remove('open');
    });

    buildSidebar();
    // ERP v3 Phase 0 (QUICK_WINS_V3=on loads static/js/shell-v3.js): accessible palette instead of the v2 modal.
    if (window.szShellV3 && window.szShellV3.buildPalette) window.szShellV3.buildPalette();
    else buildCommandModal();
  }

  function loadNotifications() {
    var pop = document.getElementById('br-notif-pop');
    window.szFetch('/api/notifications').then(function (r) { return r.json(); }).then(function (d) {
      var chunks = [];
      var approvals = d.pending_approvals || [];
      var slas = d.sla_alerts || [];
      var list = d.notifications || [];
      if (approvals.length) {
        chunks.push('<div class="sz-drop-hdr">Pending Approvals (' + approvals.length + ')</div>');
        approvals.forEach(function (a) {
          chunks.push('<a class="br-notif-item unread" href="/admin"><strong>' + esc(a.action_type) + '</strong><small>' + esc(a.reason || a.entity_type) + '</small></a>');
        });
      }
      if (slas.length) {
        chunks.push('<div class="sz-drop-hdr">SLA Watch (' + slas.length + ')</div>');
        slas.forEach(function (s) {
          chunks.push('<a class="br-notif-item unread" href="/production"><strong>' + esc(s.sla_status.toUpperCase()) + ': ' + esc(s.title) + '</strong><small>Stage: ' + esc(s.stage) + '</small></a>');
        });
      }
      if (list.length) {
        chunks.push('<div class="sz-drop-hdr">Recent Alerts &amp; Mentions</div>');
        list.slice(0, 8).forEach(function (n) {
          chunks.push('<a class="br-notif-item' + (n.is_read ? '' : ' unread') + '" href="' + esc(n.link || '#') + '" data-nid="' + n.id + '"><strong>' + esc(n.title) + '</strong><small>' + esc(n.body) + '</small></a>');
        });
      }
      pop.innerHTML = chunks.join('') || '<div style="font-size:12px;color:var(--text-muted);padding:10px;">All caught up — zero alerts.</div>';
      pop.querySelectorAll('[data-nid]').forEach(function (a) {
        a.addEventListener('click', function () {
          window.szFetch('/api/notifications/' + a.dataset.nid + '/read', { method: 'POST' });
        });
      });
    }).catch(function () {});
  }

  function buildCommandModal() {
    var backdrop = document.createElement('div');
    backdrop.id = 'sz-cmd-modal';
    backdrop.className = 'sz-modal-backdrop';
    backdrop.innerHTML =
      '<div class="sz-modal" style="width:min(480px,100%);padding:16px;">' +
        '<label class="sz-sr-only" for="sz-cmd-input">Search or jump to module</label>' +
        '<input class="br-input" id="sz-cmd-input" aria-label="Command palette filter" placeholder="Jump to any module or action… (Esc to close)" autocomplete="off">' +
        '<div id="sz-cmd-results" style="margin-top:10px;max-height:52vh;overflow:auto;"></div>' +
      '</div>';
    document.body.appendChild(backdrop);

    var inp = document.getElementById('sz-cmd-input');
    var resBox = document.getElementById('sz-cmd-results');
    inp.placeholder = 'Search or jump… (> actions, # deliverables, @ people)';

    var searchTimer = null;
    function renderSections(sections, flatItems) {
      if (sections && sections.length) {
        resBox.innerHTML = sections.map(function (sec) {
          var rows = (sec.items || []).map(function (it) {
            return '<a class="sz-cmd-item" href="' + esc(it.href || '/') + '">' +
              '<span>' + esc(it.label) + '</span>' +
              '<span style="font-size:11px;opacity:.65;">' + esc(it.meta || sec.title) + '</span>' +
            '</a>';
          }).join('');
          return '<div class="sz-drop-hdr">' + esc(sec.title) + '</div>' + rows;
        }).join('');
        var first = resBox.querySelector('.sz-cmd-item');
        if (first) first.classList.add('active');
        return;
      }
      var q = inp.value.trim().toLowerCase();
      var all = [{ title: 'Command Center (Home)', link: '/', group: 'Home' }].concat(NAV_CACHE);
      var filtered = all.filter(function (x) { return !q || x.title.toLowerCase().indexOf(q) > -1 || x.link.toLowerCase().indexOf(q) > -1; });
      if (flatItems && flatItems.length) {
        filtered = filtered.concat(flatItems.map(function (r) { return { title: r.label + ' (' + r.meta + ')', link: r.href }; }));
      }
      resBox.innerHTML = filtered.map(function (x, idx) {
        return '<a class="sz-cmd-item' + (idx === 0 ? ' active' : '') + '" href="' + esc(x.link) + '">' +
          '<span>' + esc(x.title) + '</span>' +
          '<span style="font-size:11px;opacity:.65;">' + esc(x.link) + '</span>' +
        '</a>';
      }).join('') || '<div class="sz-empty" style="padding:18px;">No matching module or record</div>';
    }

    window.openSzCommand = function () {
      backdrop.classList.add('open');
      inp.value = '';
      renderSections([], []);
      window.szFetch('/api/command/search?q=').then(function (r) { return r.json(); }).then(function (d) {
        renderSections(d.sections || [], d.results || []);
      }).catch(function () {});
      inp.focus();
    };
    document.getElementById('sz-cmd-open').onclick = window.openSzCommand;
    backdrop.onclick = function (e) { if (e.target === backdrop) backdrop.classList.remove('open'); };
    inp.addEventListener('input', function () {
      clearTimeout(searchTimer);
      var q = inp.value.trim();
      if (q.length >= 2 || q.charAt(0) === '>' || q.charAt(0) === '@' || q.charAt(0) === '#') {
        searchTimer = setTimeout(function () {
          window.szFetch('/api/command/search?q=' + encodeURIComponent(q)).then(function (r) { return r.json(); }).then(function (d) {
            renderSections(d.sections || [], d.results || []);
          }).catch(function () {});
        }, 140);
      } else {
        renderSections([], []);
      }
    });
    inp.addEventListener('keydown', function (e) {
      var items = Array.prototype.slice.call(resBox.querySelectorAll('.sz-cmd-item'));
      if (!items.length) return;
      var curIdx = items.findIndex(function (el) { return el.classList.contains('active'); });
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        if (curIdx >= 0) items[curIdx].classList.remove('active');
        items[(curIdx + 1) % items.length].classList.add('active');
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        if (curIdx >= 0) items[curIdx].classList.remove('active');
        items[(curIdx - 1 + items.length) % items.length].classList.add('active');
      } else if (e.key === 'Enter') {
        var chosen = resBox.querySelector('.sz-cmd-item.active') || items[0];
        if (chosen) location.href = chosen.getAttribute('href');
      }
    });
  }

  function buildSidebar() {
    var b = document.body;
    b.classList.add('br-side');
    if (store('sz_side_mini') === '1') b.classList.add('br-side-mini');

    var nav = document.createElement('nav');
    nav.className = 'br-side-nav';
    nav.setAttribute('aria-label', 'Modules');
    nav.innerHTML =
      '<div class="br-side-top">' +
        '<a href="/" class="br-logo-link" title="StoryZenic Digital">' +
          '<img class="sz-sidebar-lockup sz-lockup-dark" src="/static/brand/story-zenic-lockup-dark.svg" alt="Story Zenic">' +
          '<img class="sz-sidebar-lockup sz-lockup-light" src="/static/brand/story-zenic-lockup-light.svg" alt="Story Zenic">' +
        '</a>' +
        '<img class="sz-sidebar-mark" src="/static/brand/story-zenic-logo.svg" alt="SZ">' +
        '<button class="br-collapse" type="button" id="br-collapse" aria-label="Collapse sidebar" title="Collapse sidebar">' + svg('chev', 16) + '</button>' +
      '</div>' +
      '<div class="br-side-scroll" id="br-side-list"></div>' +
      '<div class="br-side-foot" id="br-side-foot"></div>';

    var back = document.createElement('div');
    back.className = 'br-side-back';
    b.appendChild(nav);
    b.appendChild(back);

    document.getElementById('br-burger').onclick = function () { b.classList.toggle('br-side-open'); };
    back.onclick = function () { b.classList.remove('br-side-open'); };
    window.addEventListener('resize', function () {
      if (window.innerWidth <= 900) b.classList.remove('br-side-open');
    });
    document.getElementById('br-collapse').onclick = function () {
      var mini = b.classList.toggle('br-side-mini');
      store('sz_side_mini', mini ? '1' : '0');
    };

    var gChordAt = 0;
    document.addEventListener('keydown', function (e) {
      var tag = (e.target && e.target.tagName || '').toUpperCase();
      var inInput = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (e.target && e.target.isContentEditable);
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        if (window.openSzCommand) window.openSzCommand();
        return;
      }
      if (e.key === 'Escape') {
        b.classList.remove('br-side-open');
        document.querySelectorAll('.sz-modal-backdrop.open').forEach(function (m) { m.classList.remove('open'); });
        return;
      }
      if (inInput || e.ctrlKey || e.metaKey || e.altKey) return;
      if (e.key === '[') {
        var colBtn = document.getElementById('br-collapse');
        if (colBtn) colBtn.click();
      } else if (e.key === '/') {
        var filterInput = document.querySelector('#people-search, input[type="search"], .sz-filter-input');
        if (filterInput) { e.preventDefault(); filterInput.focus(); }
      } else if (e.key.toLowerCase() === 'g') {
        gChordAt = Date.now();
      } else if (Date.now() - gChordAt < 900) {
        var lk = e.key.toLowerCase();
        gChordAt = 0;
        if (lk === 'h') location.href = '/';
        else if (lk === 'p') location.href = '/production';
        else if (lk === 'c') location.href = '/crm';
        else if (lk === 'i') location.href = '/inbox';
      }
    });

    var list = document.getElementById('br-side-list');
    var homeCur = location.pathname === '/' ? ' current' : '';
    list.innerHTML = '<div class="br-grp"><a class="br-nav-item' + homeCur + '" href="/">' + svg('home') + '<span>Command Center</span></a></div>';

    var collapsedMap = {};
    try { collapsedMap = JSON.parse(store('sz_grp_collapse') || '{}') || {}; } catch (e) {}

    window.szFetch('/api/nav').then(function (r) { return r.json(); }).then(function (d) {
      var u = document.getElementById('br-user');
      if (u) u.textContent = d.full_name || d.user || 'Account';
      var ur = document.getElementById('sz-user-role');
      if (ur) ur.textContent = d.role_name || d.designation || 'Member';
      var sLink = document.getElementById('sz-user-settings-link');
      if (sLink && d.can_settings) sLink.style.display = 'flex';
      var dot = document.getElementById('br-notif-dot');
      var nBtn = document.getElementById('br-notif-btn');
      if (dot && d.unread_notifications > 0) {
        dot.textContent = d.unread_notifications;
        dot.classList.add('show');
        if (nBtn) nBtn.setAttribute('aria-label', d.unread_notifications + ' unread notifications');
      }

      NAV_CACHE = d.items || [];
      if (d.nav_version === 'v3' && window.szShellV3 && window.szShellV3.renderNav) {
        window.szShellV3.renderNav(d, list);
        return;
      }
      var createBox = document.getElementById('sz-create-list');
      if (createBox) {
        var modKeys = {};
        NAV_CACHE.forEach(function (it) { modKeys[it.key] = true; });
        var qItems = [];
        if (modKeys.crm) qItems.push(['New Lead', '/crm']);
        if (modKeys.production) qItems.push(['New Deliverable', '/production']);
        if (modKeys.accounting) qItems.push(['New Invoice', '/accounting']);
        if (modKeys.calendar) qItems.push(['New Calendar Event', '/calendar?new=1']);
        if (modKeys.helpdesk) qItems.push(['Open Support Ticket', '/helpdesk']);
        if (modKeys.attendance) qItems.push(['Remote Check-In', '/attendance']);
        createBox.innerHTML = qItems.map(function (qi) {
          return '<a class="sz-drop-item" href="' + qi[1] + '"><span>+ ' + qi[0] + '</span></a>';
        }).join('') || '<div style="padding:8px 10px;font-size:12px;color:var(--text-muted);">No create shortcuts</div>';
      }

      var groups = {};
      NAV_CACHE.forEach(function (item) {
        var bucket = GROUP_MAP[item.group] || 'Operations';
        if (!groups[bucket]) groups[bucket] = [];
        groups[bucket].push(item);
      });

      var here = location.pathname;
      var activeBucket = here === '/' ? 'Core' : null;
      var activeModTitle = null;
      GROUP_ORDER.forEach(function (grp) {
        if (!groups[grp] || !groups[grp].length) return;
        var hasActive = false;
        var itemsHtml = groups[grp].map(function (x) {
          var cur = here === x.link || (x.link.length > 1 && here.indexOf(x.link) === 0 && !(x.link === '/accounting' && here.indexOf('/accounting/subscriptions') === 0));
          if (cur) { hasActive = true; activeBucket = grp; activeModTitle = x.title; }
          return '<a class="br-nav-item' + (cur ? ' current' : '') + '" href="' + esc(x.link) + '" data-t="' + esc(x.title.toLowerCase()) + '">' +
            svg(x.icon || 'grid') + '<span>' + esc(x.title) + '</span></a>';
        }).join('');
        var isCollapsed = !hasActive && collapsedMap[grp] === true;
        var html = '<div class="br-grp' + (isCollapsed ? ' collapsed' : '') + '" data-grp="' + esc(grp) + '">' +
          '<button type="button" class="br-grp-toggle"><span>' + esc(grp) + '</span>' + svg('chevDown', 12) + '</button>' +
          '<div class="br-grp-items">' + itemsHtml + '</div></div>';
        list.insertAdjacentHTML('beforeend', html);
      });

      list.querySelectorAll('.br-grp-toggle').forEach(function (btn) {
        btn.onclick = function () {
          var gEl = btn.closest('.br-grp');
          var gName = gEl.dataset.grp;
          var nowCol = gEl.classList.toggle('collapsed');
          collapsedMap[gName] = nowCol;
          store('sz_grp_collapse', JSON.stringify(collapsedMap));
        };
      });

      var foot = document.getElementById('br-side-foot');
      if (foot && d.can_settings) {
        var curSet = here.indexOf('/settings') === 0 ? ' current' : '';
        foot.innerHTML = '<a class="br-nav-item' + curSet + '" href="/settings">' + svg('settings') + '<span>Settings Hub</span></a>';
        if (curSet) { activeBucket = 'System'; activeModTitle = 'Settings Hub'; }
      }

      var crumb = document.getElementById('sz-crumb');
      var hEl = document.getElementById('br-header');
      if (crumb && hEl) {
        var pageTitle = activeModTitle || hEl.dataset.title || 'Command Center';
        var grpPart = activeBucket ? '<span style="color:var(--text-muted);">' + esc(activeBucket) + '</span><span class="sz-crumb-sep">/</span>' : '';
        crumb.innerHTML = '<a href="/" style="color:var(--text-muted);text-decoration:none;">StoryZenic</a><span class="sz-crumb-sep">/</span>' + grpPart + '<strong class="br-title">' + esc(pageTitle) + '</strong>';
      }
    }).catch(function () {});
  }

  window.szOpenChatter = function (entityType, entityId, label) {
    var modal = document.getElementById('sz-chatter-modal');
    if (!modal) {
      modal = document.createElement('div');
      modal.id = 'sz-chatter-modal';
      modal.className = 'sz-modal-backdrop';
      modal.innerHTML =
        '<div class="sz-modal" style="width:min(740px,100%);">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">' +
            '<div><span class="sz-eyebrow"><span class="sz-eyebrow-dot"></span>Chatter &amp; Activities</span><h3 id="sz-ch-title" style="margin:6px 0 0;font-size:16px;"></h3></div>' +
            '<button class="br-btn" type="button" id="sz-ch-close">Close</button>' +
          '</div>' +
          '<div class="sz-grid-2" style="gap:14px;">' +
            '<div>' +
              '<form id="sz-ch-msg-form" style="margin-bottom:10px;">' +
                '<textarea class="br-input" name="body" rows="2" required aria-label="Chatter message" placeholder="Log internal note or @mention teammate (e.g. @pm)..."></textarea>' +
                '<button class="br-btn br-btn-primary" style="margin-top:6px;" type="submit">Post Note</button>' +
              '</form>' +
              '<div id="sz-ch-msgs" style="max-height:280px;overflow-y:auto;display:flex;flex-direction:column;gap:8px;"></div>' +
            '</div>' +
            '<div>' +
              '<form id="sz-ch-act-form" style="margin-bottom:10px;">' +
                '<div style="display:flex;gap:6px;margin-bottom:6px;">' +
                  '<select class="br-input" name="activity_type" aria-label="Activity type"><option value="follow_up">Follow-up</option><option value="call">Call</option><option value="email">Email</option><option value="meeting">Meeting</option><option value="qc_review">QC Review</option></select>' +
                  '<input class="br-input" type="date" name="due_date" aria-label="Activity due date">' +
                '</div>' +
                '<input class="br-input" name="summary" required aria-label="Activity summary" placeholder="Activity summary">' +
                '<button class="br-btn" style="margin-top:6px;" type="submit">Schedule Activity</button>' +
              '</form>' +
              '<div id="sz-ch-acts" style="max-height:280px;overflow-y:auto;display:flex;flex-direction:column;gap:8px;"></div>' +
            '</div>' +
          '</div>' +
        '</div>';
      document.body.appendChild(modal);
      modal.onclick = function (e) { if (e.target === modal) modal.classList.remove('open'); };
      document.getElementById('sz-ch-close').onclick = function () { modal.classList.remove('open'); };
    }
    document.getElementById('sz-ch-title').textContent = (label || (entityType + ' #' + entityId));
    modal.dataset.etype = entityType;
    modal.dataset.eid = entityId;
    modal.classList.add('open');

    function loadChatter() {
      window.szFetch('/api/chatter/' + entityType + '/' + entityId).then(function (r) { return r.json(); }).then(function (d) {
        var mEl = document.getElementById('sz-ch-msgs');
        var msgs = d.messages || [];
        mEl.innerHTML = msgs.length ? msgs.map(function (m) {
          return '<div class="br-card" style="padding:10px;"><div style="font-size:11px;color:var(--text-muted);display:flex;justify-content:space-between;"><strong>' + esc(m.author_name || 'System') + '</strong><span>' + esc(m.message_type) + '</span></div><div style="font-size:12.5px;margin-top:4px;">' + esc(m.body) + '</div></div>';
        }).join('') : '<div class="sz-empty">No notes yet.</div>';

        var aEl = document.getElementById('sz-ch-acts');
        var acts = d.activities || [];
        aEl.innerHTML = acts.length ? acts.map(function (a) {
          var doneBtn = a.status === 'open' ? '<button class="br-btn br-btn-success" style="padding:2px 8px;font-size:11px;" data-done="' + a.id + '">Done</button>' : '<span class="br-badge ok">Done</span>';
          return '<div class="br-card" style="padding:10px;"><div style="display:flex;justify-content:space-between;align-items:center;"><span class="br-badge accent">' + esc(a.activity_type) + '</span>' + doneBtn + '</div><div style="font-size:12.5px;font-weight:600;margin-top:4px;">' + esc(a.summary) + '</div><div style="font-size:11px;color:var(--text-muted);">Due ' + esc(a.due_date) + '</div></div>';
        }).join('') : '<div class="sz-empty">No scheduled activities.</div>';
        aEl.querySelectorAll('button[data-done]').forEach(function (btn) {
          btn.onclick = function () {
            window.szFetch('/api/activities/' + btn.dataset.done + '/done', { method: 'POST', body: '{}' }).then(function () {
              window.szToast('Activity marked done');
              loadChatter();
            });
          };
        });
      });
    }

    document.getElementById('sz-ch-msg-form').onsubmit = function (e) {
      e.preventDefault();
      var body = this.body.value;
      var form = this;
      window.szFetch('/api/chatter/' + entityType + '/' + entityId + '/message', { method: 'POST', body: JSON.stringify({ body: body }) })
        .then(function (r) { return r.json(); })
        .then(function (res) {
          if (res.ok) { form.reset(); window.szToast('Note logged'); loadChatter(); }
          else window.szToast(res.error || 'Failed', 'error');
        });
    };
    document.getElementById('sz-ch-act-form').onsubmit = function (e) {
      e.preventDefault();
      var form = this;
      window.szFetch('/api/chatter/' + entityType + '/' + entityId + '/activity', {
        method: 'POST',
        body: JSON.stringify({ activity_type: form.activity_type.value, due_date: form.due_date.value, summary: form.summary.value })
      }).then(function (r) { return r.json(); }).then(function (res) {
        if (res.ok) { form.reset(); window.szToast('Activity scheduled'); loadChatter(); }
        else window.szToast(res.error || 'Failed', 'error');
      });
    };
    loadChatter();
  };

  window.szOpenModuleSettings = function (moduleKey, entityType) {
    var modal = document.getElementById('sz-modset-modal');
    if (!modal) {
      modal = document.createElement('div');
      modal.id = 'sz-modset-modal';
      modal.className = 'sz-modal-backdrop';
      modal.innerHTML =
        '<div class="sz-modal" style="width:min(680px,100%);">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">' +
            '<div><h3 id="sz-ms-title" style="margin:0;font-size:17px;">Module Settings</h3><div id="sz-ms-sub" style="font-size:12px;color:var(--text-secondary);">Zero-hardcode configuration stored in PostgreSQL</div></div>' +
            '<div style="display:flex;gap:8px;align-items:center;">' +
              '<a class="br-btn" id="sz-ms-hub-link" href="/settings?tab=' + encodeURIComponent(moduleKey) + '">Full Settings Hub →</a>' +
              '<button class="br-btn" type="button" id="sz-ms-close">Close</button>' +
            '</div>' +
          '</div>' +
          '<form id="sz-ms-form" style="display:flex;flex-direction:column;gap:10px;"></form>' +
          '<div id="sz-ms-cf-wrap" style="margin-top:16px;padding-top:14px;border-top:1px solid var(--border-subtle);display:none;">' +
            '<h4 style="margin:0 0 8px;font-size:13.5px;">Custom Fields</h4>' +
            '<div id="sz-ms-cf-list" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px;"></div>' +
            '<form id="sz-ms-cf-form" style="display:flex;gap:8px;flex-wrap:wrap;">' +
              '<input class="br-input" name="label" aria-label="Custom field label" placeholder="New field label" style="flex:1;min-width:160px;" required>' +
              '<select class="br-input" name="field_type" aria-label="Custom field type" style="width:auto;"><option value="text">Text</option><option value="number">Number</option><option value="url">URL</option><option value="date">Date</option><option value="boolean">Yes/No</option></select>' +
              '<button class="br-btn" type="submit">+ Add Field</button>' +
            '</form>' +
          '</div>' +
        '</div>';
      document.body.appendChild(modal);
      modal.onclick = function (e) { if (e.target === modal) modal.classList.remove('open'); };
      document.getElementById('sz-ms-close').onclick = function () { modal.classList.remove('open'); };
    }

    document.getElementById('sz-ms-title').textContent = moduleKey.toUpperCase() + ' Module Settings';
    modal.classList.add('open');

    window.szFetch('/settings/api/' + moduleKey).then(function (r) { return r.json(); }).then(function (d) {
      if (!d.ok) return window.szToast(d.error || 'Failed to load settings', 'error');
      var form = document.getElementById('sz-ms-form');
      var cfg = d.settings || {};
      var html = Object.keys(cfg).map(function (k) {
        var v = cfg[k];
        if (typeof v === 'boolean') {
          return '<label style="display:flex;align-items:center;gap:8px;font-size:13px;"><input type="checkbox" data-ms-key="' + esc(k) + '" data-ms-type="bool" ' + (v ? 'checked' : '') + '> <strong>' + esc(k.replace(/_/g, ' ')) + '</strong></label>';
        }
        var isJson = (typeof v === 'object' && v !== null);
        var valStr = isJson ? JSON.stringify(v, null, 2) : String(v);
        if (isJson) {
          return '<div class="sz-field"><label>' + esc(k.replace(/_/g, ' ')) + ' (JSON)</label><textarea class="br-input" rows="3" data-ms-key="' + esc(k) + '" data-ms-type="json">' + esc(valStr) + '</textarea></div>';
        }
        var typ = typeof v === 'number' ? 'number' : 'text';
        return '<div class="sz-field"><label>' + esc(k.replace(/_/g, ' ')) + '</label><input class="br-input" type="' + typ + '" step="any" data-ms-key="' + esc(k) + '" data-ms-type="' + typ + '" value="' + esc(valStr) + '"></div>';
      }).join('');
      html += '<div><button class="br-btn br-btn-primary" type="submit">Save Module Settings</button></div>';
      form.innerHTML = html;

      form.onsubmit = function (e) {
        e.preventDefault();
        var updates = {};
        try {
          form.querySelectorAll('[data-ms-key]').forEach(function (el) {
            var key = el.dataset.msKey, t = el.dataset.msType;
            if (t === 'bool') updates[key] = el.checked;
            else if (t === 'number') updates[key] = Number(el.value);
            else if (t === 'json') updates[key] = JSON.parse(el.value);
            else updates[key] = el.value;
          });
        } catch (err) {
          return window.szToast('Invalid JSON in setting field', 'error');
        }
        window.szFetch('/settings/api/' + moduleKey, { method: 'POST', body: JSON.stringify({ settings: updates }) })
          .then(function (r) { return r.json(); })
          .then(function (res) {
            if (res.ok) { window.szToast('Saved ' + moduleKey + ' settings'); modal.classList.remove('open'); }
            else window.szToast(res.error || 'Error', 'error');
          });
      };

      var cfWrap = document.getElementById('sz-ms-cf-wrap');
      if (entityType) {
        cfWrap.style.display = 'block';
        var cfList = document.getElementById('sz-ms-cf-list');
        cfList.innerHTML = (d.custom_fields || []).map(function (f) {
          return '<span class="br-badge accent">' + esc(f.label) + ' (' + esc(f.field_type) + ')</span>';
        }).join('') || '<span style="font-size:12px;color:var(--text-muted);">No custom fields yet.</span>';
        document.getElementById('sz-ms-cf-form').onsubmit = function (e) {
          e.preventDefault();
          var f = this;
          window.szFetch('/settings/api/custom-fields', {
            method: 'POST',
            body: JSON.stringify({ entity_type: entityType, label: f.label.value, field_type: f.field_type.value })
          }).then(function (r) { return r.json(); }).then(function (res) {
            if (res.ok) { f.reset(); window.szOpenModuleSettings(moduleKey, entityType); }
            else window.szToast(res.error || 'Error', 'error');
          });
        };
      } else {
        cfWrap.style.display = 'none';
      }
    });
  };

  function hydrateFormA11y() {
    document.querySelectorAll('.sz-field').forEach(function (wrap) {
      var lbl = wrap.querySelector('label');
      var ctl = wrap.querySelector('input, select, textarea');
      if (lbl && ctl && !ctl.getAttribute('aria-label')) {
        ctl.setAttribute('aria-label', lbl.textContent.trim());
      }
    });
    document.querySelectorAll('input, textarea, select').forEach(function (el) {
      if (!el.getAttribute('aria-label') && !el.id) {
        var ph = el.getAttribute('placeholder') || el.getAttribute('name') || 'Input';
        el.setAttribute('aria-label', ph);
      }
    });
  }

  function hydrateIcons() {
    document.querySelectorAll('[data-sz-icon]').forEach(function (el) {
      if (!el.innerHTML.trim()) {
        el.innerHTML = svg(el.getAttribute('data-sz-icon') || 'grid', 18);
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { boot(); hydrateFormA11y(); hydrateIcons(); });
  } else {
    boot();
    hydrateFormA11y();
    hydrateIcons();
  }
})();


/* Delegated XSS-safe Chatter launcher (data-sz-chatter + data-entity + data-id + data-label) */
document.addEventListener('click', function (ev) {
  var btn = ev.target && ev.target.closest ? ev.target.closest('[data-sz-chatter]') : null;
  if (!btn) return;
  if (typeof window.szOpenChatter === 'function') {
    window.szOpenChatter(
      btn.getAttribute('data-entity') || '',
      Number(btn.getAttribute('data-id') || 0),
      btn.getAttribute('data-label') || ''
    );
  }
});

/* Global double-submit guard on HTML <form> submissions */
document.addEventListener('submit', function (ev) {
  var form = ev.target;
  if (!form || form.tagName !== 'FORM' || form.dataset.szSubmitting === '1') {
    if (form && form.dataset.szSubmitting === '1') ev.preventDefault();
    return;
  }
  form.dataset.szSubmitting = '1';
  var btns = form.querySelectorAll('button[type="submit"], input[type="submit"]');
  btns.forEach(function (b) { b.disabled = true; b.setAttribute('aria-busy', 'true'); });
  setTimeout(function () {
    form.dataset.szSubmitting = '';
    btns.forEach(function (b) { b.disabled = false; b.removeAttribute('aria-busy'); });
  }, 4000);
});


/* Universal Custom Fields drawer/modal across all 7 entities (lead, client, contract, project, deliverable, asset, ticket) */
window.szOpenCustomFields = async function (entityType, entityId, label) {
  var modal = document.getElementById('sz-cf-modal');
  if (!modal) {
    modal = document.createElement('div');
    modal.id = 'sz-cf-modal';
    modal.className = 'sz-modal-backdrop';
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    modal.setAttribute('aria-labelledby', 'sz-cf-title');
    modal.innerHTML =
      '<div class="sz-modal" style="max-width:480px;">' +
      '<h3 id="sz-cf-title" style="margin-top:0;margin-bottom:12px;">Custom Fields</h3>' +
      '<form id="sz-cf-form" class="sz-form-grid"></form>' +
      '<div style="display:flex;gap:8px;justify-content:flex-end;margin-top:14px;">' +
      '<button type="button" class="br-btn" id="sz-cf-cancel">Close</button>' +
      '<button type="button" class="br-btn br-btn-primary" id="sz-cf-save">Save Fields</button>' +
      '</div></div>';
    document.body.appendChild(modal);
    modal.addEventListener('click', function (e) { if (e.target === modal) modal.classList.remove('open'); });
    document.getElementById('sz-cf-cancel').addEventListener('click', function () { modal.classList.remove('open'); });
  }
  document.getElementById('sz-cf-title').textContent = 'Custom Fields — ' + (label || (entityType + ' #' + entityId));
  var form = document.getElementById('sz-cf-form');
  form.innerHTML = '<p style="color:var(--text-muted);font-size:12px;">Loading…</p>';
  modal.classList.add('open');
  try {
    var r = await window.szFetch('/settings/api/custom-fields/' + encodeURIComponent(entityType) + '/' + Number(entityId));
    var d = await r.json();
    if (!r.ok) { form.innerHTML = '<p style="color:var(--danger);">' + esc(d.error || 'Failed to load') + '</p>'; return; }
    var fields = d.fields || [];
    var vals = d.values || {};
    if (!fields.length) {
      form.innerHTML = '<p style="color:var(--text-muted);font-size:12.5px;">No custom fields defined for <strong>' + esc(entityType) + '</strong> yet. Add them in Settings Hub.</p>';
      return;
    }
    form.innerHTML = fields.map(function (f) {
      var cur = vals[f.field_key] || '';
      var req = f.is_required ? ' required' : '';
      var input = '';
      if (f.field_type === 'select' && Array.isArray(f.options_json) && f.options_json.length) {
        input = '<select class="br-input" name="' + esc(f.field_key) + '"' + req + '><option value="">—</option>' +
          f.options_json.map(function (o) { return '<option value="' + esc(o) + '"' + (cur === o ? ' selected' : '') + '>' + esc(o) + '</option>'; }).join('') + '</select>';
      } else if (f.field_type === 'checkbox' || f.field_type === 'boolean') {
        input = '<label style="display:flex;align-items:center;gap:6px;"><input type="checkbox" name="' + esc(f.field_key) + '"' + (cur === 'true' ? ' checked' : '') + '> Enabled</label>';
      } else {
        var t = (f.field_type === 'number' || f.field_type === 'date' || f.field_type === 'url') ? f.field_type : 'text';
        input = '<input class="br-input" type="' + t + '" name="' + esc(f.field_key) + '" value="' + esc(cur) + '"' + req + '>';
      }
      return '<div class="sz-field"><label>' + esc(f.label) + (f.is_required ? ' *' : '') + '</label>' + input + '</div>';
    }).join('');
    document.getElementById('sz-cf-save').onclick = async function () {
      var payload = {};
      fields.forEach(function (f) {
        var el = form.elements[f.field_key];
        if (!el) return;
        payload[f.field_key] = (f.field_type === 'checkbox' || f.field_type === 'boolean') ? (el.checked ? 'true' : 'false') : el.value;
      });
      var sr = await window.szFetch('/settings/api/custom-fields/' + encodeURIComponent(entityType) + '/' + Number(entityId), {
        method: 'POST',
        body: JSON.stringify({ values: payload })
      });
      var sd = await sr.json();
      if (!sr.ok) { window.szToast(sd.error || 'Validation failed', 'error'); return; }
      window.szToast('Custom fields saved', 'success');
      modal.classList.remove('open');
    };
  } catch (e) {
    form.innerHTML = '<p style="color:var(--danger);">Error loading custom fields.</p>';
  }
};
