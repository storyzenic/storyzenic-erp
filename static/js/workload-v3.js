/* StoryZenic Digital ERP v3 Phase 1 — Workload & Capacity Matrix
 * Zero inline handlers (CSP script-src-attr 'none'). Uses window.szFetch, window.szEsc, window.szToast.
 */
(function () {
  'use strict';

  var state = {
    mode: '2w',
    startDate: '',
    data: null,
    canEditCapacity: false,
    canReassign: false,
    selectedCell: null,
    dragPayload: null
  };

  function esc(v) {
    if (window.szEsc) return window.szEsc(v);
    return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function toast(msg, level) {
    if (window.szToast) window.szToast(msg, level);
  }

  function el(id) { return document.getElementById(id); }

  function todayIso() {
    return new Date().toISOString().slice(0, 10);
  }

  function shiftIso(iso, days) {
    var p = String(iso).split('-').map(Number);
    var dt = new Date(Date.UTC(p[0], (p[1] || 1) - 1, p[2] || 1));
    dt.setUTCDate(dt.getUTCDate() + days);
    return dt.toISOString().slice(0, 10);
  }

  function normalizeBand(rawBand, pct, capHours, loadHours) {
    if (rawBand === 'warn' || rawBand === 'near_limit') return 'near_limit';
    if (rawBand === 'overloaded') return 'overloaded';
    if (rawBand === 'healthy') return 'healthy';
    if (rawBand === 'off') return loadHours > 0 ? 'overloaded' : 'off';
    if (rawBand === 'under' || rawBand === 'low') return 'low';
    if (capHours <= 0) return loadHours > 0 ? 'overloaded' : 'off';
    if (pct > 110) return 'overloaded';
    if (pct >= 90) return 'near_limit';
    if (pct >= 50) return 'healthy';
    return 'low';
  }

  function bandLabel(band) {
    if (band === 'overloaded') return 'Overloaded';
    if (band === 'near_limit' || band === 'warn') return 'Near limit';
    if (band === 'healthy') return 'Optimal';
    if (band === 'off') return 'Off';
    return 'Available';
  }

  function loadWorkload() {
    var matrix = el('sz-wl-matrix');
    if (!matrix) return;
    matrix.innerHTML = '<div class="sz-empty">Loading workload...</div>';
    var url = '/capacity/api/v3/workload?start=' + encodeURIComponent(state.startDate) + '&mode=' + encodeURIComponent(state.mode);
    window.szFetch(url)
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok || !res.j) {
          matrix.innerHTML = '<div class="sz-empty">Workload v3 API unavailable.</div>';
          return;
        }
        state.data = res.j;
        renderWorkload(res.j);
      }).catch(function () {
        matrix.innerHTML = '<div class="sz-empty">Could not load workload data.</div>';
      });
  }

  function renderWorkload(d) {
    var matrix = el('sz-wl-matrix');
    var tray = el('sz-wl-tray');
    var footer = el('sz-wl-footer');
    if (!matrix) return;

    var cols = d.columns || d.buckets || [];
    var people = d.rows || d.people || [];
    var unassigned = d.unassigned_tray || d.unassigned || d.unassigned_tasks || [];

    var colHeaders = cols.map(function (c) {
      return '<th style="text-align:center;min-width:74px;">' + esc(c.label || c.date || c.start || c) + '</th>';
    }).join('');

    var bodyRows = people.map(function (p) {
      var empId = p.employee_id || p.id;
      var cells = cols.map(function (c, idx) {
        var ck = c.key || c.date || c.start || String(idx);
        var cell = (p.cells && !Array.isArray(p.cells)) ? (p.cells[ck] || {}) : ((p.cells || [])[idx] || {});
        var load = Number(cell.load_hours != null ? cell.load_hours : (cell.used_hours || 0));
        var cap = Number(cell.capacity_hours != null ? cell.capacity_hours : (cell.cap_hours || 0));
        var pct = cell.pct != null ? Number(cell.pct) : (cap > 0 ? Math.round((load / cap) * 100) : 0);
        var band = normalizeBand(cell.band, pct, cap, load);
        var txt = load.toFixed(1) + ' / ' + cap.toFixed(0) + ' h';
        return '<td><button type="button" class="sz-wl-cell" data-band="' + esc(band) + '"' +
          ' data-wl-cell="1" data-emp-id="' + Number(empId) + '" data-col-key="' + esc(ck) + '"' +
          ' aria-label="' + esc((p.full_name || p.name) + ' ' + (c.label || ck) + ' ' + txt + ' ' + bandLabel(band)) + '">' +
          '<span>' + esc(txt) + '</span>' +
          '<small style="font-size:10px;opacity:.85;">' + pct + '% · ' + esc(bandLabel(band)) + '</small>' +
          '</button></td>';
      }).join('');

      var tracked = Number(p.tracked_this_week_hours != null ? p.tracked_this_week_hours : (p.tracked_week_hours || 0)).toFixed(1);
      var est = Number(p.estimated_this_week_hours != null ? p.estimated_this_week_hours : (p.estimate_week_hours || 0)).toFixed(1);
      var tierTxt = p.points_to_next_tier != null ? (' · ' + p.points_to_next_tier + ' pts to next tier') : '';
      var capBtn = state.canEditCapacity
        ? ' <button type="button" class="br-btn" style="height:24px;padding:0 7px;font-size:11px;" data-wl-edit-cap="' + Number(empId) + '" data-emp-name="' + esc(p.full_name || p.name) + '">Edit Cap</button>'
        : '';

      return '<tr data-wl-emp-row="' + Number(empId) + '">' +
        '<td><div><strong>' + esc(p.full_name || p.name) + '</strong>' + capBtn + '</div>' +
          '<div style="font-size:11px;color:var(--text-secondary);">' + esc(p.department || p.team || p.role_name || p.employment_type || '') + '</div></td>' +
        cells +
        '<td style="font-size:12px;font-variant-numeric:tabular-nums;white-space:nowrap;">' +
          '<strong>' + esc(tracked + 'h') + '</strong> / ' + esc(est + 'h') +
          '<div style="font-size:11px;color:var(--text-secondary);">Tracked / Est' + esc(tierTxt) + '</div>' +
        '</td>' +
      '</tr>';
    }).join('');

    matrix.innerHTML = '<div class="br-table-wrap"><table class="br-table">' +
      '<thead><tr><th>Team Member</th>' + colHeaders + '<th>This Week</th></tr></thead>' +
      '<tbody>' + (bodyRows || '<tr><td colspan="' + (cols.length + 2) + '" class="sz-empty">No production team members found.</td></tr>') + '</tbody>' +
      '</table></div>';

    if (tray) {
      tray.innerHTML = unassigned.map(function (t) {
        var kind = t.kind || 'deliverable';
        var sug = t.suggested_employee || {};
        var sugName = sug.full_name || t.suggested_employee_name || '';
        var sugId = sug.employee_id || t.suggested_employee_id || '';
        var empOpts = '<option value="">Assign to...</option>' + people.map(function (p) {
          var eid = p.employee_id || p.id;
          return '<option value="' + Number(eid) + '"' + (Number(eid) === Number(sugId) ? ' selected' : '') + '>' + esc(p.full_name || p.name) + '</option>';
        }).join('');
        return '<div class="sz-wl-tray-item" draggable="true" data-wl-drag-kind="' + esc(kind) + '" data-wl-drag-id="' + Number(t.id) + '">' +
          '<div style="display:flex;justify-content:space-between;gap:6px;align-items:flex-start;">' +
            '<strong style="font-size:12.5px;">' + esc(t.task_code ? (t.task_code + ' · ' + t.title) : t.title) + '</strong>' +
            '<span class="br-badge">' + esc(Number(t.remaining_hours || t.estimated_hours || 0).toFixed(1)) + 'h</span>' +
          '</div>' +
          '<div style="font-size:11.5px;color:var(--text-secondary);">' +
            esc(t.company_name || t.client_name || '') + (t.due_on || t.due_at ? ' · Due ' + esc(String(t.due_on || t.due_at).slice(0, 10)) : '') +
          '</div>' +
          (sugName ? '<div style="font-size:11px;color:var(--brand-yellow);">Suggested: ' + esc(sugName) + ' (' + esc(sug.free_hours != null ? sug.free_hours + 'h free' : '') + ')</div>' : '') +
          (state.canReassign
            ? '<div style="display:flex;gap:6px;">' +
                '<select class="br-select" style="min-height:30px;padding:2px 6px;font-size:11.5px;" aria-label="Select assignee" data-wl-tray-sel="' + Number(t.id) + '">' + empOpts + '</select>' +
                '<button type="button" class="br-btn br-btn-primary" style="height:30px;padding:0 10px;font-size:11.5px;" data-wl-tray-assign="' + Number(t.id) + '" data-wl-tray-kind="' + esc(kind) + '">Assign</button>' +
              '</div>'
            : '') +
        '</div>';
      }).join('') || '<div class="sz-empty" style="padding:16px 8px;">All open tasks are assigned.</div>';
    }

    if (footer) {
      var fw = d.four_week_summary || {};
      var freeH = fw.free_hours != null ? Number(fw.free_hours).toFixed(1) : (d.free_capacity_4w_hours != null ? Number(d.free_capacity_4w_hours).toFixed(0) : null);
      var approxVideos = fw.long_form_videos != null ? fw.long_form_videos : (d.approx_long_form_videos != null ? d.approx_long_form_videos : (freeH != null ? Math.floor(Number(freeH) / 12) : null));
      var sumTxt = fw.text || d.free_capacity_summary || (freeH != null ? ('Free capacity next 4 weeks: ' + freeH + ' h, about ' + approxVideos + ' long form videos') : '4-week capacity ready');
      footer.innerHTML = '<div><strong>' + esc(sumTxt) + '</strong></div>' +
        '<span style="font-size:12px;color:var(--text-secondary);">Excludes Fridays, public holidays, approved leave &amp; calendar meetings</span>';
    }

    bindDnD();
  }

  function showCellDetail(empId, colKey) {
    var box = el('sz-wl-day-detail');
    if (!box || !state.data) return;
    var people = state.data.people || state.data.rows || [];
    var cols = state.data.columns || state.data.buckets || [];
    var person = people.find(function (p) { return Number(p.employee_id || p.id) === Number(empId); });
    if (!person) return;
    var idx = cols.findIndex(function (c, i) { return String(c.key || c.date || c.start || i) === String(colKey); });
    var col = cols[idx] || { label: colKey };
    var cell = (person.cells && !Array.isArray(person.cells)) ? (person.cells[colKey] || {}) : ((person.cells || [])[idx] || {});
    var tasks = cell.tasks || [];

    var empOpts = people.map(function (p) {
      var pid = p.employee_id || p.id;
      return '<option value="' + Number(pid) + '"' + (Number(pid) === Number(empId) ? ' selected' : '') + '>' + esc(p.full_name || p.name) + '</option>';
    }).join('');

    var rowsHtml = tasks.map(function (t) {
      var kind = t.kind || 'deliverable';
      var dayHrs = t.allocated_hours != null ? t.allocated_hours : (t.daily_hours || t.remaining_hours || 0);
      return '<div class="sz-b3-list-row" draggable="true" data-wl-drag-kind="' + esc(kind) + '" data-wl-drag-id="' + Number(t.id) + '">' +
        '<div><strong>' + esc(t.task_code ? (t.task_code + ' · ' + t.title) : t.title) + '</strong>' +
          '<div style="font-size:11.5px;color:var(--text-secondary);">' + esc(Number(dayHrs).toFixed(1)) + 'h on day · Due ' + esc(String(t.due_on || t.due_at || '').slice(0, 10)) + '</div></div>' +
        (state.canReassign
          ? '<div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">' +
              '<select class="br-select" style="width:auto;min-height:30px;padding:2px 6px;font-size:11.5px;" aria-label="Reassign to" data-wl-re-emp="' + Number(t.id) + '" data-wl-re-kind="' + esc(kind) + '">' + empOpts + '</select>' +
              '<input class="br-input" type="date" style="width:auto;min-height:30px;padding:2px 6px;font-size:11.5px;" value="' + esc(String(t.due_at || t.due_on || '').slice(0, 10)) + '" aria-label="New due date" data-wl-resched="' + Number(t.id) + '" data-wl-resched-kind="' + esc(kind) + '">' +
            '</div>'
          : '') +
      '</div>';
    }).join('') || '<div class="sz-empty" style="padding:12px;">No scheduled tasks for this cell.</div>';

    box.innerHTML = '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-wrap:wrap;gap:8px;">' +
      '<strong>' + esc(person.full_name || person.name) + ' — ' + esc(col.label || colKey) + '</strong>' +
      '<span class="br-badge">' + esc(Number(cell.load_hours || 0).toFixed(1)) + ' / ' + esc(Number(cell.capacity_hours || 0).toFixed(1)) + ' h</span>' +
    '</div><div style="display:flex;flex-direction:column;gap:6px;">' + rowsHtml + '</div>';
    box.hidden = false;
    bindDnD();
  }

  function reassignTask(kind, id, employeeId) {
    window.szFetch('/capacity/api/v3/workload/reassign', {
      method: 'POST',
      body: JSON.stringify({ kind: kind || 'deliverable', id: Number(id), employee_id: Number(employeeId) })
    }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok) return toast((res.j && res.j.error) || 'Reassign failed', 'error');
        toast('Task reassigned');
        loadWorkload();
      });
  }

  function rescheduleTask(kind, id, newDueDate) {
    window.szFetch('/capacity/api/v3/workload/reschedule', {
      method: 'POST',
      body: JSON.stringify({ kind: kind || 'deliverable', id: Number(id), due_on: newDueDate })
    }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok) return toast((res.j && res.j.error) || 'Reschedule failed', 'error');
        toast('Due date updated');
        loadWorkload();
      });
  }

  function bindDnD() {
    document.querySelectorAll('[data-wl-drag-id]').forEach(function (item) {
      item.addEventListener('dragstart', function (ev) {
        state.dragPayload = { kind: item.dataset.wlDragKind || 'deliverable', id: Number(item.dataset.wlDragId) };
        if (ev.dataTransfer) {
          ev.dataTransfer.effectAllowed = 'move';
          ev.dataTransfer.setData('text/plain', JSON.stringify(state.dragPayload));
        }
      });
    });

    document.querySelectorAll('.sz-wl-cell[data-emp-id]').forEach(function (cell) {
      cell.addEventListener('dragover', function (ev) {
        ev.preventDefault();
        cell.classList.add('drag-over');
      });
      cell.addEventListener('dragleave', function () { cell.classList.remove('drag-over'); });
      cell.addEventListener('drop', function (ev) {
        ev.preventDefault();
        cell.classList.remove('drag-over');
        var payload = state.dragPayload;
        if (!payload && ev.dataTransfer) {
          try { payload = JSON.parse(ev.dataTransfer.getData('text/plain')); } catch (e) {}
        }
        state.dragPayload = null;
        if (!payload || !payload.id) return;
        reassignTask(payload.kind, payload.id, Number(cell.dataset.empId));
      });
    });
  }

  function initEvents() {
    document.addEventListener('click', function (ev) {
      var modeBtn = ev.target.closest('[data-wl-mode]');
      if (modeBtn) {
        state.mode = modeBtn.dataset.wlMode;
        document.querySelectorAll('[data-wl-mode]').forEach(function (b) {
          b.classList.toggle('active', b === modeBtn);
          b.setAttribute('aria-pressed', b === modeBtn ? 'true' : 'false');
        });
        loadWorkload();
        return;
      }

      var cell = ev.target.closest('[data-wl-cell]');
      if (cell) {
        showCellDetail(Number(cell.dataset.empId), cell.dataset.colKey);
        return;
      }

      var assignBtn = ev.target.closest('[data-wl-tray-assign]');
      if (assignBtn) {
        var tid = Number(assignBtn.dataset.wlTrayAssign);
        var kind = assignBtn.dataset.wlTrayKind || 'deliverable';
        var sel = document.querySelector('[data-wl-tray-sel="' + tid + '"]');
        if (!sel || !sel.value) return toast('Select an assignee first', 'warn');
        reassignTask(kind, tid, Number(sel.value));
        return;
      }

      var capBtn = ev.target.closest('[data-wl-edit-cap]');
      if (capBtn) {
        var modal = el('wl-cap-modal');
        if (!modal) return;
        el('wl-cap-emp-id').value = capBtn.dataset.wlEditCap;
        el('wl-cap-emp-name').textContent = capBtn.dataset.empName;
        modal.classList.add('open');
      }
    });

    document.addEventListener('change', function (ev) {
      var t = ev.target;
      if (t.dataset.wlReEmp) {
        reassignTask(t.dataset.wlReKind || 'deliverable', Number(t.dataset.wlReEmp), Number(t.value));
        return;
      }
      if (t.dataset.wlResched && t.value) {
        rescheduleTask(t.dataset.wlReschedKind || 'deliverable', Number(t.dataset.wlResched), t.value);
      }
    });

    var prev = el('sz-wl-prev');
    var next = el('sz-wl-next');
    var tod = el('sz-wl-today');
    if (prev) prev.addEventListener('click', function () { state.startDate = shiftIso(state.startDate, state.mode === '8w' ? -28 : -7); loadWorkload(); });
    if (next) next.addEventListener('click', function () { state.startDate = shiftIso(state.startDate, state.mode === '8w' ? 28 : 7); loadWorkload(); });
    if (tod) tod.addEventListener('click', function () { state.startDate = todayIso(); loadWorkload(); });

    var capForm = el('wl-cap-form');
    if (capForm) {
      capForm.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var empId = el('wl-cap-emp-id').value;
        var mode = el('wl-cap-kind').value;
        var mins = Math.max(0, Math.round(Number(el('wl-cap-hours').value || 0) * 60));
        var wdKey = String(el('wl-cap-weekday').value);
        var payload = mode === 'override'
          ? { override: { on_date: el('wl-cap-date').value, minutes: mins, reason: el('wl-cap-reason').value.trim() } }
          : { weekday_minutes: (function () { var m = {}; m[wdKey] = mins; return m; }()) };
        window.szFetch('/capacity/api/v3/capacity/' + encodeURIComponent(empId), {
          method: 'PATCH', body: JSON.stringify(payload)
        }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast((res.j && res.j.error) || 'Capacity update failed', 'error');
            el('wl-cap-modal').classList.remove('open');
            toast('Capacity updated');
            loadWorkload();
          });
      });
    }
  }

  function boot() {
    var root = el('sz-wl-v3-root');
    if (!root) return;
    state.startDate = todayIso();
    state.canEditCapacity = root.dataset.canEditCap === '1';
    state.canReassign = root.dataset.canReassign === '1';
    initEvents();
    loadWorkload();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
}());
