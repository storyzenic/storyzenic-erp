/* StoryZenic Digital ERP v3: one edit helper for every editable record (spec 06 section 6.4; QUICK_WINS_V3=on).
 *
 * GET  <url> -> {ok, <key>: record, editable_fields: [...], history: [...], options?: {field: [{value, label}]}, labels?: {field: text}}
 * PATCH <url> with only the changed fields, the record's updated_at and, for controlled fields, a reason.
 * Fields the caller may not change render as plain text, never as disabled inputs. Errors: field messages inline,
 * 409 stale shows "Someone changed this" with the current values, 403/404 show a message at the top of the form.
 * No inline event handlers (CSP): listeners are attached with addEventListener.
 */
(function () {
  'use strict';

  var DHAKA = 'Asia/Dhaka';
  var PRIORITY = [[1, 'P1'], [2, 'P2'], [3, 'P3'], [4, 'P4']];

  var FIELDS = {
    deliverable: [
      { name: 'title', label: 'Title', type: 'text', max: 200, wide: true },
      { name: 'deliverable_type', label: 'Type', type: 'text', max: 60 },
      { name: 'priority', label: 'Priority', type: 'select', choices: PRIORITY, int: true },
      { name: 'project_id', label: 'Project', type: 'select', int: true },
      { name: 'assigned_editor_id', label: 'Editor', type: 'select', int: true, nullable: true, emptyLabel: 'Unassigned' },
      { name: 'due_at', label: 'Due, Asia/Dhaka', type: 'datetime', controlledWhen: 'delivered' },
      { name: 'sla_hours', label: 'SLA, hours', type: 'number', int: true, min: 1, step: '1', controlledWhen: 'delivered' },
      { name: 'estimated_hours', label: 'Estimate, hours', type: 'number', min: 0, step: '0.25' },
      { name: 'brief_notes', label: 'Brief', type: 'textarea', max: 4000, wide: true }
    ],
    client: [
      { name: 'company_name', label: 'Company', type: 'text', max: 200, wide: true },
      { name: 'primary_contact_name', label: 'Contact name', type: 'text', max: 200 },
      { name: 'primary_email', label: 'Contact e-mail', type: 'email', max: 254 },
      { name: 'primary_phone', label: 'Phone', type: 'text', max: 40 },
      { name: 'status', label: 'Status', type: 'select', choices: [['active', 'Active'], ['paused', 'Paused'], ['churned', 'Churned']] },
      { name: 'billing_currency', label: 'Billing currency', type: 'select', choices: [['USD', 'USD'], ['EUR', 'EUR'], ['GBP', 'GBP'], ['BDT', 'BDT']] },
      { name: 'payment_terms_days', label: 'Payment terms, days', type: 'number', int: true, min: 0, step: '1' }
    ],
    goal: [
      { name: 'title', label: 'Title', type: 'text', max: 200, wide: true },
      { name: 'description', label: 'Description', type: 'textarea', max: 4000, wide: true },
      { name: 'owner_user_id', label: 'Owner', type: 'select', int: true, nullable: true, emptyLabel: 'No owner' },
      { name: 'period_id', label: 'Period', type: 'select', int: true },
      { name: 'parent_goal_id', label: 'Parent goal', type: 'select', int: true, nullable: true, emptyLabel: 'None (top level)' },
      { name: 'status', label: 'Status', type: 'select', choices: [['draft', 'Draft'], ['active', 'Active'], ['achieved', 'Achieved'], ['missed', 'Missed'], ['archived', 'Closed']] },
      { name: 'category', label: 'Category', type: 'select', choices: [['operations', 'Operations'], ['sales', 'Sales'], ['department', 'Department'], ['people', 'People']] },
      { name: 'visibility', label: 'Visibility', type: 'select', choices: [['company', 'Company'], ['department', 'Department'], ['private', 'Private']] },
      { name: 'department_id', label: 'Department', type: 'select', int: true, nullable: true, emptyLabel: 'No department' }
    ],
    key_result: [
      { name: 'title', label: 'Title', type: 'text', max: 200, wide: true },
      { name: 'metric_key', label: 'Metric', type: 'select', wide: true },
      { name: 'baseline_value', label: 'Start value', type: 'number', step: 'any' },
      { name: 'target_value', label: 'Target', type: 'number', step: 'any', controlled: true },
      { name: 'unit', label: 'Unit', type: 'select', choices: [['count', 'Count'], ['percent', 'Percent'], ['bdt', 'BDT'], ['usd', 'USD'], ['hours', 'Hours'], ['minutes', 'Minutes']] },
      { name: 'direction', label: 'Direction', type: 'select', choices: [['increase', 'Increase'], ['decrease', 'Decrease'], ['maintain', 'Maintain']] },
      { name: 'owner_user_id', label: 'Owner', type: 'select', int: true, nullable: true, emptyLabel: 'Goal owner' },
      { name: 'weight', label: 'Weight', type: 'number', min: 0.01, step: '0.01' }
    ]
  };

  var uid = 0;

  function esc(t) {
    if (window.szEsc) return window.szEsc(t);
    return String(t == null ? '' : t).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function toast(msg, level) { if (window.szToast) window.szToast(msg, level); }

  function plainNumber(v) {
    if (v === null || v === undefined || v === '') return '';
    var s = String(v);
    if (!/^-?\d+(\.\d+)?$/.test(s)) return s;
    if (s.indexOf('.') > -1) s = s.replace(/0+$/, '').replace(/\.$/, '');
    return s;
  }

  function dhakaParts(iso) {
    var d = new Date(iso);
    if (isNaN(d.getTime())) return null;
    var parts = {};
    new Intl.DateTimeFormat('en-GB', {
      timeZone: DHAKA, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'
    }).formatToParts(d).forEach(function (p) { parts[p.type] = p.value; });
    return parts;
  }
  function dhakaInputValue(iso) {
    var p = iso ? dhakaParts(iso) : null;
    return p ? p.year + '-' + p.month + '-' + p.day + 'T' + p.hour + ':' + p.minute : '';
  }
  function dhakaText(iso) {
    if (!iso) return '';
    var d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    return new Intl.DateTimeFormat('en-GB', { timeZone: DHAKA, day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' }).format(d);
  }

  function choicesFor(f, state) {
    if (f.choices) return f.choices.map(function (c) { return { value: c[0], label: c[1] }; });
    return ((state.options || {})[f.name] || []).map(function (o) { return { value: o.value, label: o.label }; });
  }

  function displayValue(f, state) {
    var v = state.record[f.name];
    if (v === null || v === undefined || v === '') return '';
    if (f.type === 'datetime') return dhakaText(v) + ' (Asia/Dhaka)';
    if (f.type === 'select') {
      var label = (state.labels || {})[f.name];
      if (label) return label;
      var hit = choicesFor(f, state).filter(function (c) { return String(c.value) === String(v); })[0];
      return hit ? hit.label : String(v);
    }
    if (f.type === 'number') return plainNumber(v);
    return String(v);
  }

  function initialInputValue(f, record) {
    var v = record[f.name];
    if (v === null || v === undefined) return '';
    if (f.type === 'datetime') return dhakaInputValue(v);
    if (f.type === 'number') return plainNumber(v);
    return String(v);
  }

  function isDelivered(record) { return record.stage === 'final_delivery' || !!record.delivered_at; }
  function isControlled(f, record) {
    return !!f.controlled || (f.controlledWhen === 'delivered' && isDelivered(record));
  }

  function fieldHtml(f, state, editable) {
    var id = state.idBase + '-' + f.name;
    var errId = id + '-err';
    var cls = 'sz-edit-field' + (f.wide ? ' wide' : '');
    if (!editable) {
      var shown = displayValue(f, state);
      return '<div class="' + cls + '"><span class="sz-edit-label">' + esc(f.label) + '</span>' +
        '<div class="sz-edit-value' + (shown ? '' : ' empty') + '">' + esc(shown || 'Not set') + '</div></div>';
    }
    var val = initialInputValue(f, state.record);
    var common = ' id="' + id + '" name="' + esc(f.name) + '" aria-describedby="' + errId + '"';
    var input;
    if (f.type === 'textarea') {
      input = '<textarea class="br-input"' + common + (f.max ? ' maxlength="' + f.max + '"' : '') + '>' + esc(val) + '</textarea>';
    } else if (f.type === 'select') {
      var opts = choicesFor(f, state);
      var has = opts.some(function (o) { return String(o.value) === val; });
      var html = f.nullable ? '<option value="">' + esc(f.emptyLabel || 'None') + '</option>' : '';
      if (val !== '' && !has) html += '<option value="' + esc(val) + '">' + esc(displayValue(f, state) || val) + '</option>';
      html += opts.map(function (o) {
        return '<option value="' + esc(o.value) + '"' + (String(o.value) === val ? ' selected' : '') + '>' + esc(o.label) + '</option>';
      }).join('');
      input = '<select class="br-input"' + common + '>' + html + '</select>';
    } else if (f.type === 'datetime') {
      input = '<input class="br-input" type="datetime-local"' + common + ' value="' + esc(val) + '">';
    } else if (f.type === 'number') {
      input = '<input class="br-input" type="number" inputmode="decimal"' + common + ' value="' + esc(val) + '"' +
        (f.min !== undefined ? ' min="' + f.min + '"' : '') + ' step="' + esc(f.step || 'any') + '">';
    } else {
      input = '<input class="br-input" type="' + (f.type === 'email' ? 'email' : 'text') + '"' + common + ' value="' + esc(val) + '"' +
        (f.max ? ' maxlength="' + f.max + '"' : '') + '>';
    }
    return '<div class="' + cls + '"><label for="' + id + '">' + esc(f.label) +
      (isControlled(f, state.record) ? ' <span class="sz-edit-note">(reason needed)</span>' : '') + '</label>' + input +
      '<div class="sz-edit-err" id="' + errId + '" aria-live="polite"></div></div>';
  }

  function historyHtml(history) {
    var rows = (history || []).slice(0, 10).map(function (h) {
      var nd = h.new_data || {};
      var keys = Object.keys(nd).filter(function (k) { return k.charAt(0) !== '_'; });
      var what = (h.action || '').replace(/_/g, ' ');
      var detail = keys.length ? ': ' + keys.join(', ').replace(/_/g, ' ') : '';
      var reason = nd._reason ? ' (reason: ' + nd._reason + ')' : '';
      return '<li>' + esc(dhakaText(h.created_at)) + ', ' + esc(h.actor_email || 'system') + ', ' + esc(what + detail + reason) + '</li>';
    });
    if (!rows.length) return '';
    return '<details class="sz-edit-history"><summary>History (' + rows.length + ')</summary><ol>' + rows.join('') + '</ol></details>';
  }

  function readValue(f, el) {
    var raw = el.value;
    if (f.type === 'select' && f.int) return raw === '' ? null : parseInt(raw, 10);
    if (f.type === 'number') return raw.trim();
    if (f.type === 'datetime') return raw;
    return raw;
  }

  function changed(f, before, after) {
    if (f.type === 'number') {
      if (after === '') return before !== null && before !== undefined && before !== '';
      return before === null || before === undefined || Number(before) !== Number(after);
    }
    if (f.type === 'select' && f.int) {
      var b = before === null || before === undefined ? null : Number(before);
      return b !== after;
    }
    if (f.type === 'datetime') return dhakaInputValue(before) !== after;
    var bs = before === null || before === undefined ? '' : String(before);
    return bs.trim() !== String(after).trim();
  }

  function render(state) {
    var allowed = state.editable;
    var fields = FIELDS[state.entity] || [];
    var any = fields.some(function (f) { return allowed.indexOf(f.name) > -1; });
    var archived = !!state.record.archived_at;
    var html = '<div class="sz-edit-banner-slot"></div>';
    if (archived) html += '<div class="sz-edit-banner warn">This record is archived. Restore it to make changes.</div>';
    else if (!any) html += '<div class="sz-edit-banner">You can view this record. Your role cannot change it.</div>';
    html += '<form class="sz-edit-form" novalidate>' + fields.map(function (f) {
      return fieldHtml(f, state, !archived && allowed.indexOf(f.name) > -1);
    }).join('');
    if (any && !archived) {
      var rid = state.idBase + '-reason';
      html += '<div class="sz-edit-field wide sz-edit-reason" hidden><label for="' + rid + '">Reason for the change</label>' +
        '<input class="br-input" type="text" id="' + rid + '" name="__reason" maxlength="500" aria-describedby="' + rid + '-err">' +
        '<div class="sz-edit-err" id="' + rid + '-err" aria-live="polite"></div></div>';
      html += '<div class="sz-edit-actions wide" style="grid-column:1/-1;">' +
        (state.inline ? '' : '<button type="button" class="br-btn sz-edit-cancel">Cancel</button>') +
        '<button type="submit" class="br-btn br-btn-primary">Save changes</button></div>';
    }
    html += '</form>' + historyHtml(state.history);
    state.body.innerHTML = html;
    var form = state.body.querySelector('form');
    form.addEventListener('submit', function (ev) { ev.preventDefault(); save(state); });
    form.addEventListener('input', function () { updateReasonVisibility(state); });
    form.addEventListener('change', function () { updateReasonVisibility(state); });
    var cancel = form.querySelector('.sz-edit-cancel');
    if (cancel && state.close) cancel.addEventListener('click', state.close);
    if (state.focusFirst) {
      var first = form.querySelector('input, select, textarea');
      if (first) first.focus();
    }
  }

  function collect(state) {
    var form = state.body.querySelector('form');
    var out = {};
    (FIELDS[state.entity] || []).forEach(function (f) {
      if (state.editable.indexOf(f.name) < 0) return;
      var el = form.elements[f.name];
      if (!el) return;
      var v = readValue(f, el);
      if (changed(f, state.record[f.name], v)) out[f.name] = v;
    });
    return out;
  }

  function updateReasonVisibility(state) {
    var form = state.body.querySelector('form');
    var row = form && form.querySelector('.sz-edit-reason');
    if (!row) return;
    var diff = collect(state);
    var need = (FIELDS[state.entity] || []).some(function (f) { return diff.hasOwnProperty(f.name) && isControlled(f, state.record); });
    if (need || state.forceReason) row.hidden = false;
    else if (!row.querySelector('input').value) row.hidden = true;
  }

  function clearErrors(state) {
    state.body.querySelectorAll('.sz-edit-err').forEach(function (e) { e.textContent = ''; });
    state.body.querySelectorAll('[aria-invalid]').forEach(function (e) { e.removeAttribute('aria-invalid'); });
    var slot = state.body.querySelector('.sz-edit-banner-slot');
    if (slot) slot.innerHTML = '';
  }

  function fieldError(state, name, msg) {
    var id = state.idBase + '-' + (name === 'reason' ? 'reason' : name);
    var input = document.getElementById(id);
    var err = document.getElementById(id + '-err');
    if (input) input.setAttribute('aria-invalid', 'true');
    if (err) err.textContent = msg;
    return !!err;
  }

  function banner(state, cls, html) {
    var slot = state.body.querySelector('.sz-edit-banner-slot');
    if (slot) slot.innerHTML = '<div class="sz-edit-banner ' + cls + '" role="alert">' + html + '</div>';
  }

  function labelOf(entity, name) {
    var f = (FIELDS[entity] || []).filter(function (x) { return x.name === name; })[0];
    return f ? f.label : name.replace(/_/g, ' ');
  }

  function showStale(state, current) {
    var cur = current || {};
    var lines = (FIELDS[state.entity] || []).filter(function (f) {
      return cur.hasOwnProperty(f.name) && String(cur[f.name]) !== String(state.record[f.name]);
    }).map(function (f) {
      var shown = displayValue(f, { record: cur, options: state.options, labels: {} });
      return '<li>' + esc(f.label) + ': now ' + esc(shown || 'not set') + '</li>';
    });
    banner(state, 'warn', '<strong>Someone changed this, reload.</strong> Your changes were not saved.' +
      (lines.length ? '<ul>' + lines.join('') + '</ul>' : '') +
      '<div style="margin-top:8px;"><button type="button" class="br-btn sz-edit-reload">Reload current values</button></div>');
    var btn = state.body.querySelector('.sz-edit-reload');
    if (btn) btn.addEventListener('click', function () { load(state); });
  }

  function save(state) {
    clearErrors(state);
    var body = collect(state);
    var names = Object.keys(body);
    if (!names.length) { banner(state, '', 'Nothing changed.'); return; }
    var bad = false;
    (FIELDS[state.entity] || []).forEach(function (f) {
      if (!body.hasOwnProperty(f.name)) return;
      if (f.type === 'number' && body[f.name] === '') { fieldError(state, f.name, 'Enter a number'); bad = true; }
      if (f.type === 'datetime' && body[f.name] === '') { fieldError(state, f.name, 'Pick a date and time'); bad = true; }
    });
    if (bad) return;
    var reasonEl = state.body.querySelector('input[name="__reason"]');
    var reason = reasonEl ? reasonEl.value.trim() : '';
    if (reason) body.reason = reason;
    body.updated_at = state.record.updated_at;
    var submit = state.body.querySelector('button[type="submit"]');
    if (submit) { submit.disabled = true; submit.setAttribute('aria-busy', 'true'); }
    window.szFetch(state.url, { method: 'PATCH', body: JSON.stringify(body) })
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { return { status: r.status, j: j }; }); })
      .then(function (res) {
        if (submit) { submit.disabled = false; submit.removeAttribute('aria-busy'); }
        var j = res.j || {};
        if (res.status === 200 && j.ok) {
          state.record = j[state.key] || state.record;
          toast((j.changed || []).length ? 'Saved' : 'Nothing changed');
          if (state.onSaved) state.onSaved(state.record, j.changed || [], j);
          else load(state);
          return;
        }
        var code = j.code || '';
        if (res.status === 409 && code === 'stale') { showStale(state, j.current); return; }
        if (res.status === 409 && code === 'archived') { banner(state, 'warn', 'This record is archived. Restore it first.'); return; }
        if (res.status === 400 && code === 'reason_required') {
          state.forceReason = true;
          updateReasonVisibility(state);
          var which = (j.fields || []).map(function (n) { return labelOf(state.entity, n); }).join(', ');
          fieldError(state, 'reason', 'A reason of at least 5 characters is needed to change ' + which + '.');
          var re = state.body.querySelector('input[name="__reason"]');
          if (re) re.focus();
          return;
        }
        if (res.status === 400 && code === 'validation_error' && j.fields && typeof j.fields === 'object') {
          var shownAll = true;
          Object.keys(j.fields).forEach(function (n) { shownAll = fieldError(state, n, j.fields[n]) && shownAll; });
          banner(state, 'bad', esc(shownAll ? 'Check the highlighted fields.' : (j.error || 'Some fields are invalid.')));
          var firstBad = state.body.querySelector('[aria-invalid="true"]');
          if (firstBad) firstBad.focus();
          return;
        }
        if (res.status === 403 && code === 'field_forbidden') {
          (j.fields || []).forEach(function (n) { fieldError(state, n, 'Your role cannot change this field.'); });
          banner(state, 'bad', esc(j.error || 'Your role cannot change some of these fields.'));
          return;
        }
        if (res.status === 403) { banner(state, 'bad', esc(j.error || 'Your role cannot change this record.')); return; }
        if (res.status === 404) { banner(state, 'bad', 'This record no longer exists.'); return; }
        banner(state, 'bad', esc(j.error || 'Could not save. Try again.'));
      })
      .catch(function () {
        if (submit) { submit.disabled = false; submit.removeAttribute('aria-busy'); }
        banner(state, 'bad', 'Could not reach the server. Your changes were not saved.');
      });
  }

  function load(state) {
    state.body.innerHTML = '<div class="sz-edit-note">Loading</div>';
    state.forceReason = false;
    return window.szFetch(state.url)
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { return { status: r.status, j: j }; }); })
      .then(function (res) {
        var j = res.j || {};
        if (res.status !== 200 || !j.ok) {
          var msg = res.status === 404 ? 'This record no longer exists, or editing is switched off.' :
            res.status === 403 ? 'Your role cannot open this record.' : (j.error || 'Could not load this record.');
          state.body.innerHTML = '<div class="sz-edit-banner bad" role="alert">' + esc(msg) + '</div>';
          return;
        }
        state.record = j[state.key] || {};
        state.editable = j.editable_fields || [];
        state.history = j.history || [];
        state.options = j.options || {};
        state.labels = j.labels || {};
        render(state);
        if (state.onLoaded) state.onLoaded(state.record, j);
      })
      .catch(function () {
        state.body.innerHTML = '<div class="sz-edit-banner bad" role="alert">Could not reach the server.</div>';
      });
  }

  function newState(opts, body) {
    uid += 1;
    return {
      entity: opts.entity,
      url: opts.url,
      key: opts.key || opts.entity,
      body: body,
      idBase: 'sz-edit-' + uid,
      inline: !!opts.inline,
      onSaved: opts.onSaved || null,
      onLoaded: opts.onLoaded || null,
      focusFirst: !opts.inline,
      record: {},
      editable: [],
      history: [],
      options: {},
      labels: {}
    };
  }

  /* Inline mode: render the form into an existing container (e.g. the production drawer). */
  function mount(container, opts) {
    var state = newState(Object.assign({}, opts, { inline: true }), container);
    load(state);
    return state;
  }

  /* Dialog mode: modal with focus trap, Esc to close, focus returned to the opener. */
  var dialog = null;
  function ensureDialog() {
    if (dialog) return dialog;
    var root = document.createElement('div');
    root.className = 'sz-modal-backdrop sz-edit-backdrop';
    root.id = 'sz-edit-modal';
    root.innerHTML = '<div class="sz-modal sz-edit-dialog" role="dialog" aria-modal="true" aria-labelledby="sz-edit-title">' +
      '<div class="sz-edit-head"><h2 class="sz-edit-title" id="sz-edit-title">Edit</h2>' +
      '<button type="button" class="br-btn sz-edit-x">Close</button></div>' +
      '<div class="sz-edit-body"></div></div>';
    document.body.appendChild(root);
    var d = { root: root, title: root.querySelector('#sz-edit-title'), body: root.querySelector('.sz-edit-body'), lastFocus: null, state: null };
    function close() {
      root.classList.remove('open');
      if (d.lastFocus && d.lastFocus.focus && document.contains(d.lastFocus)) d.lastFocus.focus();
    }
    d.close = close;
    root.querySelector('.sz-edit-x').addEventListener('click', close);
    root.addEventListener('mousedown', function (ev) { if (ev.target === root) close(); });
    root.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); close(); return; }
      if (ev.key !== 'Tab') return;
      var f = Array.prototype.slice.call(root.querySelectorAll('button:not([disabled]), input:not([type="hidden"]), select, textarea, summary, a[href]'))
        .filter(function (el) { return el.offsetParent !== null || el === document.activeElement; });
      if (!f.length) return;
      var first = f[0];
      var last = f[f.length - 1];
      if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); }
      else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
    });
    dialog = d;
    return d;
  }

  function open(opts) {
    var d = ensureDialog();
    d.lastFocus = document.activeElement;
    d.title.textContent = opts.title || 'Edit';
    var state = newState(opts, d.body);
    state.close = d.close;
    state.focusFirst = true;
    var userSaved = opts.onSaved;
    state.onSaved = function (record, changedList, j) {
      if (userSaved) userSaved(record, changedList, j);
      if (opts.keepOpen) load(state);
      else d.close();
    };
    d.state = state;
    d.root.classList.add('open');
    d.body.focus();
    load(state).then(function () {
      if (!d.root.querySelector('input, select, textarea')) d.root.querySelector('.sz-edit-x').focus();
    });
    return state;
  }

  /* POST helper for archive / restore / copy style actions: resolves {status, j}. */
  function post(url, body) {
    return window.szFetch(url, { method: 'POST', body: JSON.stringify(body || {}) })
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { return { status: r.status, j: j }; }); });
  }

  /* A message that survives the page reload that follows a change. */
  function flash(msg) {
    try { sessionStorage.setItem('sz-flash', String(msg)); } catch (e) { /* storage blocked */ }
  }
  function showFlash() {
    var msg = null;
    try { msg = sessionStorage.getItem('sz-flash'); sessionStorage.removeItem('sz-flash'); } catch (e) { msg = null; }
    if (msg) toast(msg);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', showFlash);
  else showFlash();

  window.SZEdit = {
    FIELDS: FIELDS,
    open: open,
    mount: mount,
    post: post,
    flash: flash,
    dhakaText: dhakaText,
    plainNumber: plainNumber
  };
}());
