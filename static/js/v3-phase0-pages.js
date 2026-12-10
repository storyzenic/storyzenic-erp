/* StoryZenic Digital ERP v3 Phase 0B page wiring (loaded only while QUICK_WINS_V3=on).
 * Zero inline event handlers (CSP script-src-attr 'none'): all listeners use addEventListener.
 */
(function () {
  'use strict';

  function esc(t) {
    if (window.szEsc) return window.szEsc(t);
    return String(t == null ? '' : t).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function toast(msg, level) {
    if (window.szToast) window.szToast(msg, level);
  }

  function postAction(url, body, okMsg, onDone) {
    if (!window.SZEdit) return;
    window.SZEdit.post(url, body || {}).then(function (res) {
      if (res.status >= 200 && res.status < 300 && res.j && res.j.ok) {
        if (onDone) { onDone(res.j); return; }
        window.SZEdit.flash(okMsg);
        location.reload();
        return;
      }
      toast((res.j && res.j.error) || 'Action failed', 'error');
    }).catch(function () {
      toast('Could not reach the server.', 'error');
    });
  }

  /* ------------------------------------------------ Goals, KRs & Clients actions */
  document.addEventListener('click', function (ev) {
    var btn = ev.target && ev.target.closest ? ev.target.closest('[data-v3-action]') : null;
    if (!btn) return;
    var act = btn.getAttribute('data-v3-action');
    var id = btn.getAttribute('data-id');
    var title = btn.getAttribute('data-title') || '';
    var updatedAt = btn.getAttribute('data-updated-at') || '';

    if (act === 'edit-goal' && window.SZEdit) {
      window.SZEdit.open({
        entity: 'goal',
        url: '/goals/api/goals/' + encodeURIComponent(id),
        key: 'goal',
        title: 'Edit goal: ' + (title || '#' + id),
        onSaved: function () {
          window.SZEdit.flash('Goal updated');
          location.reload();
        }
      });
    } else if (act === 'archive-goal') {
      postAction('/goals/api/goals/' + encodeURIComponent(id) + '/archive', updatedAt ? { updated_at: updatedAt } : {}, 'Goal archived');
    } else if (act === 'restore-goal') {
      postAction('/goals/api/goals/' + encodeURIComponent(id) + '/restore', updatedAt ? { updated_at: updatedAt } : {}, 'Goal restored');
    } else if (act === 'copy-goal') {
      postAction('/goals/api/goals/' + encodeURIComponent(id) + '/copy', {}, 'Goal copied', function (j) {
        var n = j.key_results_copied || 0;
        window.SZEdit.flash('Copied goal to next period (' + n + ' key result' + (n === 1 ? '' : 's') + ')');
        if (j.goal && j.goal.period_id) {
          location.href = '/goals?period_id=' + encodeURIComponent(j.goal.period_id) + '#goal-' + encodeURIComponent(j.goal.id);
        } else {
          location.reload();
        }
      });
    } else if (act === 'edit-kr' && window.SZEdit) {
      window.SZEdit.open({
        entity: 'key_result',
        url: '/goals/api/key-results/' + encodeURIComponent(id),
        key: 'key_result',
        title: 'Edit key result: ' + (title || '#' + id),
        onSaved: function () {
          window.SZEdit.flash('Key result updated');
          location.reload();
        }
      });
    } else if (act === 'archive-kr') {
      postAction('/goals/api/key-results/' + encodeURIComponent(id) + '/archive', updatedAt ? { updated_at: updatedAt } : {}, 'Key result archived');
    } else if (act === 'restore-kr') {
      postAction('/goals/api/key-results/' + encodeURIComponent(id) + '/restore', updatedAt ? { updated_at: updatedAt } : {}, 'Key result restored');
    } else if (act === 'edit-client' && window.SZEdit) {
      window.SZEdit.open({
        entity: 'client',
        url: '/clients/api/clients/' + encodeURIComponent(id),
        key: 'client',
        title: 'Edit client: ' + (title || '#' + id),
        onSaved: function () {
          window.SZEdit.flash('Client updated');
          location.href = '/clients?client=' + encodeURIComponent(id);
        }
      });
    }
  });

  /* ------------------------------------------------ Deep links (?open=, ?client=, #goal-) */
  function handleDeepLinks() {
    var params;
    try {
      params = new URLSearchParams(location.search || '');
    } catch (e) {
      params = null;
    }
    if (params) {
      var openId = params.get('open');
      if (openId && /^\d+$/.test(openId) && typeof window.openDelivDrawer === 'function') {
        window.openDelivDrawer(Number(openId));
      }
      var clientId = params.get('client');
      var tabParam = params.get('tab');
      if ((clientId || tabParam === 'clients') && document.getElementById('tab-clients')) {
        document.querySelectorAll('.sz-tab').forEach(function (b) { b.classList.remove('active'); });
        document.querySelectorAll('.sz-panel').forEach(function (p) { p.classList.remove('active'); });
        var tabBtn = document.querySelector('.sz-tab[data-tab="clients"]');
        if (tabBtn) tabBtn.classList.add('active');
        document.getElementById('tab-clients').classList.add('active');
        if (clientId && /^\d+$/.test(clientId)) {
          var row = document.getElementById('client-' + clientId);
          if (row) {
            row.classList.add('sz-v3-highlight');
            if (row.scrollIntoView) row.scrollIntoView({ block: 'center' });
          }
        }
      }
    }
    if (/^#goal-\d+$/.test(location.hash || '')) {
      var gEl = document.getElementById(location.hash.slice(1));
      if (gEl) gEl.classList.add('sz-v3-highlight');
    }
  }

  /* ------------------------------------------------ Settings: HR Rule Values */
  function renderPendingApprovals(box, pending) {
    if (!box) return;
    if (!pending || !pending.length) {
      box.innerHTML = '';
      return;
    }
    var html = '<strong style="font-size:12.5px;">Pending HR Policy Approvals (' + pending.length + ')</strong>';
    pending.forEach(function (p) {
      var diffCount = (p.diff || []).length;
      html += '<div class="sz-edit-banner warn">Approval #' + esc(p.approval_id) +
        ' · Effective ' + esc(p.effective_from || 'today') +
        (diffCount ? ' · ' + diffCount + ' change(s)' : '') +
        ' · <a href="/admin">Review in Approvals</a></div>';
    });
    box.innerHTML = html;
  }

  function initHrRuleValues() {
    var form = document.getElementById('hr-rule-values-form');
    if (!form) return;
    var banner = document.getElementById('hr-rv-banner');
    var pendingBox = document.getElementById('hr-rule-values-pending');
    var fieldMap = {
      late_grace_minutes: ['hr-rv-grace', 'hr-rv-grace-err'],
      friday_lunch_bdt: ['hr-rv-lunch', 'hr-rv-lunch-err'],
      effective_from: ['hr-rv-eff', 'hr-rv-eff-err'],
      reason: ['hr-rv-reason', 'hr-rv-reason-err']
    };

    function clearState() {
      if (banner) banner.innerHTML = '';
      Object.keys(fieldMap).forEach(function (k) {
        var inp = document.getElementById(fieldMap[k][0]);
        var err = document.getElementById(fieldMap[k][1]);
        if (inp) inp.removeAttribute('aria-invalid');
        if (err) err.textContent = '';
      });
    }

    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      clearState();
      var body = {};
      var gVal = (document.getElementById('hr-rv-grace').value || '').trim();
      var lVal = (document.getElementById('hr-rv-lunch').value || '').trim();
      var eVal = (document.getElementById('hr-rv-eff').value || '').trim();
      var rVal = (document.getElementById('hr-rv-reason').value || '').trim();
      if (gVal !== '') body.late_grace_minutes = gVal;
      if (lVal !== '') body.friday_lunch_bdt = lVal;
      if (eVal !== '') body.effective_from = eVal;
      if (rVal !== '') body.reason = rVal;

      var btn = form.querySelector('button[type="submit"]');
      if (btn) { btn.disabled = true; btn.setAttribute('aria-busy', 'true'); }
      window.szFetch('/settings/api/hr/rule-values', {
        method: 'POST',
        body: JSON.stringify(body)
      }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (j) { return { status: r.status, j: j }; });
      }).then(function (res) {
        if (btn) { btn.disabled = false; btn.removeAttribute('aria-busy'); }
        var j = res.j || {};
        if (res.status === 202 && j.ok) {
          toast('Submitted for dual-control approval #' + j.approval_id, 'warn');
          if (banner) {
            banner.innerHTML = '<div class="sz-edit-banner warn" role="status">Pending dual-control approval #' +
              esc(j.approval_id) + ' (effective ' + esc(j.effective_from) + '). A second user must approve it in <a href="/admin">Approvals</a>.</div>';
          }
          window.szFetch('/settings/api/hr/rule-values').then(function (gr) { return gr.json(); }).then(function (gd) {
            if (gd && gd.ok) renderPendingApprovals(pendingBox, gd.pending || []);
          }).catch(function () {});
          return;
        }
        if (res.status === 400 && j.fields && typeof j.fields === 'object') {
          Object.keys(j.fields).forEach(function (k) {
            var pair = fieldMap[k];
            if (!pair) return;
            var inp = document.getElementById(pair[0]);
            var err = document.getElementById(pair[1]);
            if (inp) inp.setAttribute('aria-invalid', 'true');
            if (err) err.textContent = j.fields[k];
          });
        }
        if (banner) {
          var cls = res.status === 409 ? 'warn' : 'bad';
          banner.innerHTML = '<div class="sz-edit-banner ' + cls + '" role="alert">' + esc(j.error || 'Could not submit HR rule values.') + '</div>';
        }
      }).catch(function () {
        if (btn) { btn.disabled = false; btn.removeAttribute('aria-busy'); }
        if (banner) banner.innerHTML = '<div class="sz-edit-banner bad" role="alert">Could not reach the server.</div>';
      });
    });
  }

  /* ------------------------------------------------ Settings: CRM Assignment Rules */
  function initAssignmentRules() {
    var root = document.getElementById('crm-assignment-rules-root');
    if (!root) return;
    var roles = [];
    var staffUsers = [];
    try { roles = JSON.parse(root.dataset.roles || '[]'); } catch (e) { roles = []; }
    try { staffUsers = JSON.parse(root.dataset.users || '[]'); } catch (e) { staffUsers = []; }

    function renderRules(rules) {
      if (!rules || !rules.length) {
        root.innerHTML = '<div class="sz-empty">No assignment rules configured yet.</div>';
        return;
      }
      root.innerHTML = rules.map(function (rule) {
        var rid = Number(rule.id);
        var isRolePool = typeof rule.user_pool === 'string';
        var selectedRole = isRolePool ? rule.user_pool : ((roles[0] && roles[0].code) || '');
        var selectedIds = Array.isArray(rule.user_pool) ? rule.user_pool.map(Number) : [];
        var sourceVal = (rule.condition_json && rule.condition_json.source) ? String(rule.condition_json.source) : '';
        var roleOpts = roles.map(function (r) {
          return '<option value="' + esc(r.code) + '"' + (r.code === selectedRole ? ' selected' : '') + '>' + esc(r.name) + ' (' + esc(r.code) + ')</option>';
        }).join('');
        var userChecks = staffUsers.map(function (u) {
          var checked = selectedIds.indexOf(Number(u.id)) > -1 ? ' checked' : '';
          return '<label><input type="checkbox" name="pool_users" value="' + esc(u.id) + '"' + checked + '> <span>' + esc(u.full_name) + '</span></label>';
        }).join('');
        return '<form class="sz-rule-card sz-v3-form" data-rule-id="' + rid + '" novalidate>' +
          '<div class="sz-edit-field wide sz-rule-banner"></div>' +
          '<div class="sz-edit-field"><label for="ar-name-' + rid + '">Rule name</label>' +
            '<input class="br-input" id="ar-name-' + rid + '" name="name" type="text" maxlength="120" value="' + esc(rule.name || '') + '"></div>' +
          '<div class="sz-edit-field"><label for="ar-strategy-' + rid + '">Strategy</label>' +
            '<select class="br-select" id="ar-strategy-' + rid + '" name="strategy">' +
              '<option value="round_robin"' + (rule.strategy === 'round_robin' ? ' selected' : '') + '>Round robin</option>' +
              '<option value="load_balance"' + (rule.strategy === 'load_balance' ? ' selected' : '') + '>Load balance (fewest open deals)</option>' +
            '</select></div>' +
          '<div class="sz-edit-field"><label for="ar-source-' + rid + '">Lead source filter</label>' +
            '<input class="br-input" id="ar-source-' + rid + '" name="source" type="text" maxlength="40" value="' + esc(sourceVal) + '" placeholder="website"></div>' +
          '<div class="sz-edit-field"><label for="ar-active-' + rid + '">Status</label>' +
            '<label style="display:inline-flex;align-items:center;gap:8px;min-height:36px;font-size:13px;">' +
              '<input type="checkbox" id="ar-active-' + rid + '" name="is_active"' + (rule.is_active ? ' checked' : '') + '> Active rule</label></div>' +
          '<fieldset class="sz-edit-field wide sz-v3-fieldset">' +
            '<legend>Assignee pool</legend>' +
            '<div class="sz-rule-mode">' +
              '<label><input type="radio" name="pool_mode_' + rid + '" value="role"' + (isRolePool ? ' checked' : '') + '> Role pool</label>' +
              '<label><input type="radio" name="pool_mode_' + rid + '" value="users"' + (!isRolePool ? ' checked' : '') + '> Specific people</label>' +
            '</div>' +
            '<div class="sz-rule-role-wrap"' + (isRolePool ? '' : ' hidden') + ' style="margin-top:8px;">' +
              '<select class="br-select" name="pool_role" aria-label="Role pool">' + roleOpts + '</select>' +
            '</div>' +
            '<div class="sz-rule-pool"' + (!isRolePool ? '' : ' hidden') + '>' + userChecks + '</div>' +
          '</fieldset>' +
          '<div class="sz-edit-actions wide" style="grid-column:1/-1;">' +
            '<button type="submit" class="br-btn br-btn-primary">Save Assignment Rule</button>' +
          '</div>' +
        '</form>';
      }).join('');

      var ruleById = {};
      rules.forEach(function (r) { ruleById[String(r.id)] = r; });

      root.querySelectorAll('.sz-rule-card').forEach(function (form) {
        var rid = form.getAttribute('data-rule-id');
        var banner = form.querySelector('.sz-rule-banner');
        var roleWrap = form.querySelector('.sz-rule-role-wrap');
        var usersWrap = form.querySelector('.sz-rule-pool');
        form.querySelectorAll('input[name="pool_mode_' + rid + '"]').forEach(function (radio) {
          radio.addEventListener('change', function () {
            var useRole = radio.value === 'role' && radio.checked;
            roleWrap.hidden = !useRole;
            usersWrap.hidden = useRole;
          });
        });

        form.addEventListener('submit', function (ev) {
          ev.preventDefault();
          banner.innerHTML = '';
          var current = ruleById[rid] || {};
          var modeEl = form.querySelector('input[name="pool_mode_' + rid + '"]:checked');
          var mode = modeEl ? modeEl.value : 'role';
          var pool;
          if (mode === 'role') {
            pool = form.querySelector('select[name="pool_role"]').value;
          } else {
            pool = Array.prototype.slice.call(form.querySelectorAll('input[name="pool_users"]:checked')).map(function (c) {
              return Number(c.value);
            });
          }
          var src = (form.querySelector('input[name="source"]').value || '').trim();
          var payload = {
            name: (form.querySelector('input[name="name"]').value || '').trim(),
            strategy: form.querySelector('select[name="strategy"]').value,
            is_active: form.querySelector('input[name="is_active"]').checked,
            condition_json: src ? { source: src } : {},
            user_pool: pool,
            updated_at: current.updated_at
          };
          var btn = form.querySelector('button[type="submit"]');
          if (btn) { btn.disabled = true; btn.setAttribute('aria-busy', 'true'); }
          window.szFetch('/crm/api/assignment-rules/' + encodeURIComponent(rid), {
            method: 'PATCH',
            body: JSON.stringify(payload)
          }).then(function (r) {
            return r.json().catch(function () { return {}; }).then(function (j) { return { status: r.status, j: j }; });
          }).then(function (res) {
            if (btn) { btn.disabled = false; btn.removeAttribute('aria-busy'); }
            var j = res.j || {};
            if (res.status === 200 && j.ok) {
              if (j.rule) ruleById[rid] = j.rule;
              toast('Assignment rule saved');
              banner.innerHTML = '<div class="sz-edit-banner" role="status">Saved.</div>';
              return;
            }
            if (res.status === 409 && j.code === 'stale') {
              banner.innerHTML = '<div class="sz-edit-banner warn" role="alert">Someone changed this rule. <button type="button" class="br-btn sz-rule-reload">Reload</button></div>';
              var rBtn = banner.querySelector('.sz-rule-reload');
              if (rBtn) rBtn.addEventListener('click', loadRules);
              return;
            }
            var detail = '';
            if (j.fields && typeof j.fields === 'object' && !Array.isArray(j.fields)) {
              detail = ' ' + Object.keys(j.fields).map(function (k) { return k + ': ' + j.fields[k]; }).join('; ');
            }
            banner.innerHTML = '<div class="sz-edit-banner bad" role="alert">' + esc((j.error || 'Could not save rule.') + detail) + '</div>';
          }).catch(function () {
            if (btn) { btn.disabled = false; btn.removeAttribute('aria-busy'); }
            banner.innerHTML = '<div class="sz-edit-banner bad" role="alert">Could not reach the server.</div>';
          });
        });
      });
    }

    function loadRules() {
      root.innerHTML = '<div class="sz-edit-note">Loading assignment rules...</div>';
      window.szFetch('/crm/api/assignment-rules').then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (j) { return { status: r.status, j: j }; });
      }).then(function (res) {
        if (res.status === 200 && res.j && res.j.ok) {
          renderRules(res.j.rules || []);
          return;
        }
        root.innerHTML = '<div class="sz-edit-banner bad" role="alert">' + esc((res.j && res.j.error) || 'Could not load assignment rules.') + '</div>';
      }).catch(function () {
        root.innerHTML = '<div class="sz-edit-banner bad" role="alert">Could not reach the server.</div>';
      });
    }

    loadRules();
  }

  function init() {
    handleDeepLinks();
    initHrRuleValues();
    initAssignmentRules();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
}());
