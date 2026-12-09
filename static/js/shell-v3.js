/* StoryZenic Digital ERP v3 shell (loaded only while QUICK_WINS_V3=on).
 *
 * - Grouped sidebar (Home, Work, Sales, Team, Money, System) from /api/nav `groups`, already filtered by role rights.
 * - "+ New" menu from /api/nav `create_menu`, keyboard operable (menu button pattern).
 * - Ctrl/Cmd+K palette: dialog with a combobox and listbox, focus trap, Esc to close, arrow keys to move,
 *   results from GET /api/v3/palette/search (pages, actions and records the user may open).
 * No inline event handlers (CSP script-src-attr 'none'): everything is wired with addEventListener.
 */
(function () {
  'use strict';

  var COLLAPSE_KEY = 'sz_grp_collapse_v3';

  function esc(t) {
    if (window.szEsc) return window.szEsc(t);
    return String(t == null ? '' : t).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function icon(name, size) { return window.szIconSvg ? window.szIconSvg(name, size) : ''; }
  function store(k, v) {
    try {
      if (v === undefined) return localStorage.getItem(k);
      localStorage.setItem(k, v);
    } catch (e) { /* storage blocked: state is not remembered */ }
    return null;
  }
  function safeHref(h) {
    var s = String(h || '/');
    return s.charAt(0) === '/' && s.charAt(1) !== '/' ? s : '/';
  }

  /* ------------------------------------------------------------------ sidebar */

  function currentLink(groups, here) {
    var best = null;
    groups.forEach(function (g) {
      (g.items || []).forEach(function (it) {
        var link = it.link || '';
        if (link === '/' || !link) return;
        if (here === link || here.indexOf(link + '/') === 0) {
          if (!best || link.length > best.link.length) best = { link: link, title: it.title, group: g.group };
        }
      });
    });
    return best;
  }

  function renderCreateMenu(items) {
    var wrap = document.getElementById('sz-create-wrap');
    var btn = document.getElementById('sz-create-btn');
    var pop = document.getElementById('sz-create-pop');
    var box = document.getElementById('sz-create-list');
    if (!wrap || !btn || !pop || !box) return;
    box.innerHTML = items.length ? items.map(function (it) {
      return '<a class="sz-drop-item" role="menuitem" tabindex="-1" href="' + esc(safeHref(it.href)) + '"><span>' + esc(it.label) + '</span></a>';
    }).join('') : '<div class="sz-v3-muted" role="none">Nothing to create with your role</div>';
    btn.setAttribute('aria-haspopup', 'menu');
    btn.setAttribute('aria-expanded', 'false');
    btn.setAttribute('aria-controls', 'sz-create-pop');
    btn.setAttribute('aria-label', 'New');
    pop.setAttribute('role', 'menu');
    pop.setAttribute('aria-label', 'Create new');
    var hdr = pop.querySelector('.sz-drop-hdr');
    if (hdr) { hdr.textContent = 'Create new'; hdr.setAttribute('role', 'none'); }

    function entries() { return Array.prototype.slice.call(box.querySelectorAll('[role="menuitem"]')); }
    function sync() { btn.setAttribute('aria-expanded', wrap.classList.contains('open') ? 'true' : 'false'); }
    function close(focusBtn) {
      wrap.classList.remove('open');
      sync();
      if (focusBtn) btn.focus();
    }
    btn.addEventListener('click', function (ev) {
      sync();
      // A keyboard "click" (Enter / Space) has detail 0: move focus into the menu.
      if (wrap.classList.contains('open') && ev.detail === 0) {
        var first = entries()[0];
        if (first) first.focus();
      }
    });
    btn.addEventListener('keydown', function (ev) {
      if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
        ev.preventDefault();
        wrap.classList.add('open');
        sync();
        var list = entries();
        if (list.length) (ev.key === 'ArrowDown' ? list[0] : list[list.length - 1]).focus();
      }
    });
    pop.addEventListener('keydown', function (ev) {
      var list = entries();
      var idx = list.indexOf(document.activeElement);
      if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
        ev.preventDefault();
        if (!list.length) return;
        var step = ev.key === 'ArrowDown' ? 1 : -1;
        list[(idx + step + list.length) % list.length].focus();
      } else if (ev.key === 'Home' || ev.key === 'End') {
        ev.preventDefault();
        if (list.length) (ev.key === 'Home' ? list[0] : list[list.length - 1]).focus();
      } else if (ev.key === 'Escape') {
        ev.preventDefault();
        ev.stopPropagation();
        close(true);
      } else if (ev.key === 'Tab') {
        close(false);
      }
    });
    document.addEventListener('click', function () { setTimeout(sync, 0); }, true);
  }

  function renderNav(d, list) {
    var groups = d.groups || [];
    var here = location.pathname;
    var active = currentLink(groups, here);
    var collapsed = {};
    try { collapsed = JSON.parse(store(COLLAPSE_KEY) || '{}') || {}; } catch (e) { collapsed = {}; }

    var html = groups.map(function (g, gi) {
      var hasActive = !!(active && (g.items || []).some(function (it) { return it.link === active.link; }));
      var isCollapsed = !hasActive && collapsed[g.group] === true;
      var items = (g.items || []).map(function (it) {
        var cur = !!(active && it.link === active.link);
        return '<a class="br-nav-item' + (cur ? ' current' : '') + '" href="' + esc(safeHref(it.link)) + '"' +
          (cur ? ' aria-current="page"' : '') + ' data-t="' + esc(String(it.title).toLowerCase()) + '">' +
          icon(it.icon || 'grid') + '<span>' + esc(it.title) + '</span></a>';
      }).join('');
      return '<div class="br-grp sz-v3-grp' + (isCollapsed ? ' collapsed' : '') + '" data-grp="' + esc(g.group) + '">' +
        '<button type="button" class="br-grp-toggle" aria-expanded="' + (isCollapsed ? 'false' : 'true') + '" aria-controls="sz-v3-grp-' + gi + '">' +
          '<span>' + esc(g.group) + '</span>' + icon('chevDown', 12) + '</button>' +
        '<div class="br-grp-items" id="sz-v3-grp-' + gi + '">' + items + '</div></div>';
    }).join('');
    list.insertAdjacentHTML('beforeend', html);
    list.querySelectorAll('.sz-v3-grp .br-grp-toggle').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var gEl = btn.closest('.br-grp');
        var now = gEl.classList.toggle('collapsed');
        btn.setAttribute('aria-expanded', now ? 'false' : 'true');
        collapsed[gEl.getAttribute('data-grp')] = now;
        store(COLLAPSE_KEY, JSON.stringify(collapsed));
      });
    });
    var nav = list.closest('nav');
    if (nav) nav.setAttribute('aria-label', 'Main');

    renderCreateMenu(d.create_menu || []);

    var crumb = document.getElementById('sz-crumb');
    var hEl = document.getElementById('br-header');
    if (crumb && hEl) {
      var title = active ? active.title : (hEl.getAttribute('data-title') || 'Command Center');
      var grp = active ? '<span class="sz-v3-crumb-grp">' + esc(active.group) + '</span><span class="sz-crumb-sep">/</span>' : '';
      crumb.innerHTML = '<a href="/" class="sz-v3-crumb-home">StoryZenic</a><span class="sz-crumb-sep">/</span>' + grp +
        '<strong class="br-title">' + esc(title) + '</strong>';
    }
  }

  /* ------------------------------------------------------------------ palette */

  var pal = null;

  function buildPalette() {
    var root = document.createElement('div');
    root.id = 'sz-pal';
    root.className = 'sz-modal-backdrop sz-pal-backdrop';
    root.innerHTML =
      '<div class="sz-modal sz-pal" role="dialog" aria-modal="true" aria-labelledby="sz-pal-title">' +
        '<div class="sz-pal-head">' +
          '<h2 class="sz-pal-title" id="sz-pal-title">Search or jump</h2>' +
          '<button type="button" class="br-btn sz-pal-close" id="sz-pal-close">Close</button>' +
        '</div>' +
        '<label class="sz-sr-only" for="sz-pal-input">Search pages, records and actions</label>' +
        '<input class="br-input sz-pal-input" id="sz-pal-input" type="text" role="combobox" aria-expanded="true"' +
          ' aria-controls="sz-pal-list" aria-autocomplete="list" aria-describedby="sz-pal-hint" autocomplete="off"' +
          ' spellcheck="false" placeholder="Pages, clients, videos, goals, people">' +
        '<div class="sz-pal-list" id="sz-pal-list" role="listbox" aria-label="Results"></div>' +
        '<p class="sz-pal-hint" id="sz-pal-hint"><kbd>Up</kbd> <kbd>Down</kbd> to move, <kbd>Enter</kbd> to open, <kbd>Esc</kbd> to close</p>' +
        '<div class="sz-sr-only" id="sz-pal-status" role="status" aria-live="polite"></div>' +
      '</div>';
    document.body.appendChild(root);

    var dialog = root.querySelector('.sz-pal');
    var input = root.querySelector('#sz-pal-input');
    var listEl = root.querySelector('#sz-pal-list');
    var status = root.querySelector('#sz-pal-status');
    var closeBtn = root.querySelector('#sz-pal-close');
    var lastFocus = null;
    var seq = 0;
    var timer = null;
    var activeIdx = -1;

    function options() { return Array.prototype.slice.call(listEl.querySelectorAll('[role="option"]')); }

    function setActive(idx) {
      var opts = options();
      if (!opts.length) { activeIdx = -1; input.removeAttribute('aria-activedescendant'); return; }
      activeIdx = (idx + opts.length) % opts.length;
      opts.forEach(function (o, i) {
        var on = i === activeIdx;
        o.classList.toggle('active', on);
        o.setAttribute('aria-selected', on ? 'true' : 'false');
      });
      input.setAttribute('aria-activedescendant', opts[activeIdx].id);
      if (opts[activeIdx].scrollIntoView) opts[activeIdx].scrollIntoView({ block: 'nearest' });
    }

    function section(title, idBase, rows, start) {
      if (!rows.length) return { html: '', next: start };
      var n = start;
      var body = rows.map(function (r) {
        var id = 'sz-pal-opt-' + (n++);
        return '<a class="sz-pal-opt" role="option" id="' + id + '" tabindex="-1" aria-selected="false" href="' + esc(safeHref(r.href)) + '">' +
          '<span class="sz-pal-label">' + esc(r.label) + '</span><span class="sz-pal-meta">' + esc(r.meta || '') + '</span></a>';
      }).join('');
      return {
        html: '<div role="group" aria-labelledby="' + idBase + '"><div class="sz-pal-group" id="' + idBase + '" role="presentation">' + esc(title) + '</div>' + body + '</div>',
        next: n
      };
    }

    function render(d) {
      var parts = [];
      var n = 0;
      [['Records', 'sz-pal-g-rec', d.records || []], ['Pages', 'sz-pal-g-pages', d.pages || []], ['Actions', 'sz-pal-g-act', d.actions || []]]
        .forEach(function (s) {
          var out = section(s[0], s[1], s[2], n);
          n = out.next;
          if (out.html) parts.push(out.html);
        });
      listEl.innerHTML = parts.join('') || '<div class="sz-pal-empty" role="presentation">No matches. Try a client name, a video title or a person.</div>';
      status.textContent = n ? (n + (n === 1 ? ' result' : ' results')) : 'No results';
      setActive(0);
    }

    function message(text) {
      listEl.innerHTML = '<div class="sz-pal-empty" role="presentation">' + esc(text) + '</div>';
      status.textContent = text;
      activeIdx = -1;
      input.removeAttribute('aria-activedescendant');
    }

    function load(q) {
      var mine = ++seq;
      window.szFetch('/api/v3/palette/search?q=' + encodeURIComponent(q)).then(function (r) {
        if (mine !== seq) return null;
        if (r.status === 429) { message('Too many searches. Wait a moment and type again.'); return null; }
        if (!r.ok) { message('Search is not available right now.'); return null; }
        return r.json();
      }).then(function (d) {
        if (d && mine === seq) render(d);
      }).catch(function () {
        if (mine === seq) message('Search is not available right now.');
      });
    }

    function open() {
      if (root.classList.contains('open')) { input.select(); return; }
      lastFocus = document.activeElement;
      root.classList.add('open');
      input.value = '';
      message('Loading');
      load('');
      input.focus();
    }

    function close() {
      root.classList.remove('open');
      clearTimeout(timer);
      if (lastFocus && lastFocus.focus && document.contains(lastFocus)) lastFocus.focus();
    }

    function go() {
      var opts = options();
      var chosen = opts[activeIdx] || opts[0];
      if (chosen) location.href = chosen.getAttribute('href');
    }

    input.addEventListener('input', function () {
      clearTimeout(timer);
      var q = input.value.trim();
      timer = setTimeout(function () { load(q); }, 150);
    });
    input.addEventListener('keydown', function (ev) {
      if (ev.key === 'ArrowDown') { ev.preventDefault(); setActive(activeIdx + 1); }
      else if (ev.key === 'ArrowUp') { ev.preventDefault(); setActive(activeIdx - 1); }
      else if (ev.key === 'Enter') { ev.preventDefault(); go(); }
    });
    root.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        ev.stopPropagation();
        close();
      } else if (ev.key === 'Tab') {
        // Focus trap: the dialog has two stops, the search box and the Close button.
        ev.preventDefault();
        (document.activeElement === input ? closeBtn : input).focus();
      }
    });
    listEl.addEventListener('mousemove', function (ev) {
      var opt = ev.target.closest ? ev.target.closest('[role="option"]') : null;
      if (!opt) return;
      var idx = options().indexOf(opt);
      if (idx > -1 && idx !== activeIdx) setActive(idx);
    });
    closeBtn.addEventListener('click', close);
    root.addEventListener('mousedown', function (ev) { if (ev.target === root) close(); });

    var pill = document.getElementById('sz-cmd-open');
    if (pill) {
      pill.setAttribute('aria-haspopup', 'dialog');
      pill.setAttribute('aria-controls', 'sz-pal');
      var pillLabel = pill.querySelector('span');
      if (pillLabel) pillLabel.textContent = 'Search or jump';
      pill.addEventListener('click', function (ev) { ev.preventDefault(); open(); });
    }
    window.openSzCommand = open;
    pal = { open: open, close: close, root: root, dialog: dialog };
  }

  window.szShellV3 = {
    renderNav: renderNav,
    buildPalette: buildPalette,
    palette: function () { return pal; }
  };
}());
