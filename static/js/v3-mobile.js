/* StoryZenic Digital ERP v3 Phase 6 — Mobile Bottom Nav, More Drawer, Touch Swipe, Table Cards & PWA Shell
 * Zero inline event handlers (CSP script-src-attr 'none').
 */
(function () {
  'use strict';

  var MOBILE_MAX_PX = 640;

  function esc(v) {
    if (window.szEsc) return window.szEsc(v);
    return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function safeHref(h) {
    var s = String(h || '/');
    return s.charAt(0) === '/' && s.charAt(1) !== '/' ? s : '/';
  }

  function icon(name, size) {
    return window.szIconSvg ? window.szIconSvg(name, size) : '';
  }

  /* ------------------------------------------------------------------ PWA Service Worker */
  function registerServiceWorker() {
    if (!('serviceWorker' in navigator)) return;
    window.addEventListener('load', function () {
      // Root URL so the worker's scope is the whole app; drop the old /static/-scoped registration.
      if (navigator.serviceWorker.getRegistrations) {
        navigator.serviceWorker.getRegistrations().then(function (regs) {
          regs.forEach(function (reg) {
            if (reg.scope && /\/static\/$/.test(reg.scope)) reg.unregister();
          });
        }).catch(function () {});
      }
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(function () {});
    });
  }

  /* ------------------------------------------------------------------ Table Card Labels */
  function hydrateTableLabels(root) {
    var scope = root || document;
    var tables = scope.querySelectorAll('.br-table-wrap .br-table, .br-card > .br-table');
    tables.forEach(function (tbl) {
      var headers = [];
      var headRow = tbl.querySelector('thead tr');
      if (headRow) {
        Array.prototype.forEach.call(headRow.children, function (th) {
          headers.push((th.textContent || '').replace(/\s+/g, ' ').trim());
        });
      }
      if (!headers.length) return;
      tbl.querySelectorAll('tbody tr, tfoot tr').forEach(function (tr) {
        var idx = 0;
        Array.prototype.forEach.call(tr.children, function (cell) {
          var span = Number(cell.getAttribute('colspan') || 1);
          if (span <= 1 && !cell.hasAttribute('data-label') && headers[idx]) {
            cell.setAttribute('data-label', headers[idx]);
          }
          idx += span;
        });
      });
    });
  }

  function observeDynamicTables() {
    hydrateTableLabels(document);
    if (!window.MutationObserver || !document.body) return;
    var scheduled = false;
    var obs = new MutationObserver(function () {
      if (scheduled) return;
      scheduled = true;
      window.requestAnimationFrame(function () {
        scheduled = false;
        hydrateTableLabels(document);
      });
    });
    obs.observe(document.body, { childList: true, subtree: true });
  }

  /* ------------------------------------------------------------------ Bottom Nav & More Drawer */
  function markActiveBottomNav() {
    var nav = document.getElementById('sz-mobile-bottom-nav');
    if (!nav) return;
    document.body.classList.add('sz-has-bottom-nav');
    var here = location.pathname;
    nav.querySelectorAll('a.sz-mnav-item').forEach(function (a) {
      var href = a.getAttribute('href') || '/';
      var active = false;
      if (href === '/' || href === '/overview') {
        active = here === '/' || here === '/overview';
      } else {
        active = here === href || here.indexOf(href + '/') === 0;
      }
      a.classList.toggle('active', active);
      if (active) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    });
  }

  function renderMoreGroups(groups) {
    var host = document.getElementById('sz-mobile-more-links');
    if (!host || !groups || !groups.length) return;
    var here = location.pathname;
    host.innerHTML = groups.map(function (grp) {
      var items = (grp.items || []).map(function (it) {
        var link = safeHref(it.link);
        var cur = link !== '/' && (here === link || here.indexOf(link + '/') === 0);
        return '<a class="sz-mnav-link' + (cur ? ' current' : '') + '" href="' + esc(link) + '"' +
          (cur ? ' aria-current="page"' : '') + '>' +
          icon(it.icon || 'grid', 16) +
          '<span>' + esc(it.title) + '</span></a>';
      }).join('');
      if (!items) return '';
      return '<section class="sz-mobile-drawer-grp">' +
        '<div class="sz-mobile-drawer-grp-title">' + esc(grp.group) + '</div>' +
        '<div class="sz-mobile-drawer-grid">' + items + '</div>' +
      '</section>';
    }).join('');
  }

  function hydrateMoreDrawerFromNav() {
    var host = document.getElementById('sz-mobile-more-links');
    if (!host) return;
    window.szFetch('/api/nav').then(function (r) {
      return r.ok ? r.json() : null;
    }).then(function (d) {
      if (!d) return;
      if (Array.isArray(d.groups) && d.groups.length) {
        renderMoreGroups(d.groups);
        return;
      }
      if (Array.isArray(d.items) && d.items.length) {
        var buckets = {};
        var order = [];
        d.items.forEach(function (it) {
          var grp = it.group || 'Modules';
          if (!buckets[grp]) { buckets[grp] = []; order.push(grp); }
          buckets[grp].push(it);
        });
        renderMoreGroups(order.map(function (g) { return { group: g, items: buckets[g] }; }));
      }
    }).catch(function () {});
  }

  function initBottomNavDrawer() {
    var nav = document.getElementById('sz-mobile-bottom-nav');
    var moreBtn = document.getElementById('sz-mobile-more-btn');
    var backdrop = document.getElementById('sz-mobile-more-drawer');
    var closeBtn = document.getElementById('sz-mobile-more-close');
    if (!nav || !moreBtn || !backdrop) return;

    markActiveBottomNav();
    hydrateMoreDrawerFromNav();

    var lastFocus = null;
    function openDrawer() {
      lastFocus = document.activeElement;
      backdrop.hidden = false;
      moreBtn.setAttribute('aria-expanded', 'true');
      if (closeBtn) closeBtn.focus();
    }

    function closeDrawer() {
      backdrop.hidden = true;
      moreBtn.setAttribute('aria-expanded', 'false');
      if (lastFocus && lastFocus.focus && document.contains(lastFocus)) {
        lastFocus.focus();
      }
    }

    moreBtn.addEventListener('click', function () {
      if (backdrop.hidden) openDrawer();
      else closeDrawer();
    });
    if (closeBtn) closeBtn.addEventListener('click', closeDrawer);
    backdrop.addEventListener('click', function (ev) {
      if (ev.target === backdrop) closeDrawer();
    });
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && !backdrop.hidden) {
        ev.preventDefault();
        closeDrawer();
      }
    });

    var searchBtn = document.getElementById('sz-mobile-search-btn');
    if (searchBtn) {
      searchBtn.addEventListener('click', function () {
        closeDrawer();
        if (window.openSzCommand) window.openSzCommand();
      });
    }
    var themeBtn = document.getElementById('sz-mobile-theme-btn');
    if (themeBtn) {
      themeBtn.addEventListener('click', function () {
        var realThemeBtn = document.getElementById('br-theme');
        if (realThemeBtn) realThemeBtn.click();
      });
    }
  }

  /* ------------------------------------------------------------------ Board Swipe & Touch Polish */
  function bindBoardSwipe(containerSelector, navSelector, btnSelector) {
    var container = document.querySelector(containerSelector);
    if (!container) return;
    var startX = 0;
    var startY = 0;
    var tracking = false;

    container.addEventListener('touchstart', function (ev) {
      if (window.innerWidth > MOBILE_MAX_PX) return;
      if (!ev.touches || ev.touches.length !== 1) return;
      startX = ev.touches[0].clientX;
      startY = ev.touches[0].clientY;
      tracking = true;
    }, { passive: true });

    container.addEventListener('touchend', function (ev) {
      if (!tracking || window.innerWidth > MOBILE_MAX_PX) return;
      tracking = false;
      if (!ev.changedTouches || !ev.changedTouches.length) return;
      var dx = ev.changedTouches[0].clientX - startX;
      var dy = ev.changedTouches[0].clientY - startY;
      if (Math.abs(dx) < 60 || Math.abs(dx) < Math.abs(dy) * 1.5) return;
      var nav = document.querySelector(navSelector);
      if (!nav) return;
      var btns = Array.prototype.slice.call(nav.querySelectorAll(btnSelector));
      if (!btns.length) return;
      var idx = btns.findIndex(function (b) {
        return b.classList.contains('active') || b.classList.contains('br-btn-primary');
      });
      if (idx < 0) idx = 0;
      var nextIdx = dx < 0 ? Math.min(btns.length - 1, idx + 1) : Math.max(0, idx - 1);
      if (nextIdx !== idx) {
        btns[nextIdx].click();
        if (btns[nextIdx].scrollIntoView) {
          btns[nextIdx].scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' });
        }
      }
    }, { passive: true });
  }

  function initBoardTouchActions() {
    bindBoardSwipe('#sz-b3-board', '#sz-b3-mobile-col-nav', '[data-b3-mcol]');
    bindBoardSwipe('#c3-deals-board', '#c3-mobile-col-nav', '[data-c3-mstage]');

    // Long-press on Board v3 card or tap on a status chip opens the status quick-picker.
    var boardHost = document.getElementById('sz-b3-root');
    if (!boardHost) return;

    var pressTimer = null;
    boardHost.addEventListener('touchstart', function (ev) {
      if (window.innerWidth > MOBILE_MAX_PX) return;
      var card = ev.target && ev.target.closest ? ev.target.closest('.sz-b3-card') : null;
      if (!card) return;
      if (ev.target.closest('button, a, input, select')) return;
      pressTimer = setTimeout(function () {
        card.focus({ preventScroll: true });
        card.dispatchEvent(new KeyboardEvent('keydown', { key: 's', bubbles: true }));
      }, 520);
    }, { passive: true });

    ['touchend', 'touchmove', 'touchcancel'].forEach(function (evName) {
      boardHost.addEventListener(evName, function () {
        if (pressTimer) {
          clearTimeout(pressTimer);
          pressTimer = null;
        }
      }, { passive: true });
    });

    boardHost.addEventListener('click', function (ev) {
      var chip = ev.target && ev.target.closest ? ev.target.closest('.sz-status-chip') : null;
      if (!chip) return;
      if (chip.closest('.sz-modal-backdrop')) return;
      var rowOrCard = chip.closest('[data-deliv-id]');
      if (!rowOrCard) return;
      var id = rowOrCard.getAttribute('data-deliv-id');
      var card = document.querySelector('.sz-b3-card[data-deliv-id="' + id + '"]');
      if (card) {
        ev.stopPropagation();
        card.focus({ preventScroll: true });
        card.dispatchEvent(new KeyboardEvent('keydown', { key: 's', bubbles: true }));
      } else {
        var openTrigger = rowOrCard.querySelector('[data-b3-open]');
        if (openTrigger) {
          ev.stopPropagation();
          openTrigger.click();
        }
      }
    });
  }

  function boot() {
    registerServiceWorker();
    initBottomNavDrawer();
    observeDynamicTables();
    initBoardTouchActions();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
}());
