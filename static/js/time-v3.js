/* StoryZenic Digital ERP v3 Phase 1 — Time Tracking UI (My Week, Team, Reports, Void+Replace Edit)
 * Zero inline handlers (CSP script-src-attr 'none'). Preserves v2 timer/manual/void actions.
 */
(function () {
  'use strict';

  var state = {
    weekStart: '',
    reportFrom: '',
    reportTo: '',
    activeTab: 'my-week',
    weekData: null,
    teamData: null,
    reportData: null,
    editEntry: null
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

  function fmtHoursFromSeconds(sec) {
    var s = Math.max(0, Number(sec || 0));
    var h = s / 3600;
    return h.toFixed(2) + 'h';
  }

  function fmtHm(mins) {
    var m = Math.max(0, Math.round(Number(mins || 0)));
    var h = Math.floor(m / 60);
    var r = m % 60;
    return h + ':' + (r < 10 ? '0' + r : r);
  }

  function currentMondayIso() {
    var d = new Date();
    var day = d.getDay();
    var diff = (day === 0 ? -6 : 1) - day;
    var mon = new Date(d.getFullYear(), d.getMonth(), d.getDate() + diff);
    return mon.toISOString().slice(0, 10);
  }

  function shiftIsoDate(iso, deltaDays) {
    var p = String(iso).split('-').map(Number);
    var dt = new Date(Date.UTC(p[0], (p[1] || 1) - 1, p[2] || 1));
    dt.setUTCDate(dt.getUTCDate() + deltaDays);
    return dt.toISOString().slice(0, 10);
  }

  function dhakaInputValue(iso) {
    if (!iso) return '';
    var d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    var p = {};
    new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Dhaka', year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', hourCycle: 'h23'
    }).formatToParts(d).forEach(function (part) { p[part.type] = part.value; });
    return p.year + '-' + p.month + '-' + p.day + 'T' + p.hour + ':' + p.minute;
  }

  function loadWeek() {
    var host = el('sz-time-week-grid');
    if (!host) return;
    host.innerHTML = '<div class="sz-empty">Loading week grid...</div>';
    var url = '/work/api/v3/time/week?week_start=' + encodeURIComponent(state.weekStart);
    window.szFetch(url)
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok || !res.j) {
          host.innerHTML = '<div class="sz-empty">Weekly timesheet API unavailable. Use manual time logging below.</div>';
          return;
        }
        state.weekData = res.j;
        renderWeekGrid(res.j);
      }).catch(function () {
        host.innerHTML = '<div class="sz-empty">Could not load week grid.</div>';
      });
  }

  function renderWeekGrid(d) {
    var host = el('sz-time-week-grid');
    if (!host) return;
    var days = d.days || [];
    var rows = d.rows || [];
    var weekRow = d.timesheet_week || {};
    var statusEl = el('sz-time-week-status');
    var lblEl = el('sz-time-week-label');
    if (lblEl) lblEl.textContent = 'Week of ' + (d.week_start || state.weekStart);
    if (statusEl) {
      var st = weekRow.status || 'open';
      statusEl.textContent = st.toUpperCase();
      statusEl.className = 'br-badge ' + (st === 'approved' ? 'ok' : st === 'submitted' ? 'accent' : '');
    }

    if (!days.length) {
      host.innerHTML = '<div class="sz-empty">No days returned for this week.</div>';
      return;
    }

    var thDays = days.map(function (dy) {
      var dk = dy.date || dy;
      return '<th class="sz-time-grid-cell">' + esc(dy.label || dk) + '</th>';
    }).join('');

    var bodyRows = rows.map(function (r) {
      var dayMap = r.daily_minutes || r.by_day || {};
      var rowLabel = r.label || r.title || 'Work item';
      var cells = days.map(function (dy) {
        var dk = dy.date || dy;
        var mins = Number(dayMap[dk] || 0);
        return '<td class="sz-time-grid-cell">' +
          '<button type="button" class="sz-time-cell-btn' + (mins > 0 ? ' has-hours' : '') + '"' +
          ' data-time-cell="1" data-date="' + esc(dk) + '"' +
          ' data-deliv-id="' + esc(r.deliverable_id || '') + '"' +
          ' data-task-id="' + esc(r.internal_task_id || '') + '"' +
          ' data-label="' + esc(rowLabel) + '">' +
          (mins > 0 ? esc(fmtHm(mins)) : '+') +
          '</button></td>';
      }).join('');
      return '<tr><td><strong>' + esc(rowLabel) + '</strong>' +
        (r.task_code ? ' <span class="sz-b3-code">' + esc(r.task_code) + '</span>' : '') +
        '</td>' + cells +
        '<td class="sz-num"><strong>' + esc(fmtHm(r.total_minutes || 0)) + '</strong></td></tr>';
    }).join('');

    var footCells = days.map(function (dy) {
      var dk = dy.date || dy;
      var dm = Number((d.daily_totals && d.daily_totals[dk]) || 0);
      return '<td class="sz-time-grid-cell"><strong>' + esc(fmtHm(dm)) + '</strong></td>';
    }).join('');

    var weekTotal = d.week_total_minutes != null ? d.week_total_minutes : (d.total_minutes || 0);
    host.innerHTML = '<div class="br-table-wrap"><table class="br-table">' +
      '<thead><tr><th>Task / Deliverable</th>' + thDays + '<th class="sz-num">Total</th></tr></thead>' +
      '<tbody>' + (bodyRows || '<tr><td colspan="' + (days.length + 2) + '" class="sz-empty">No entries logged this week yet. Click a task below or add a manual entry.</td></tr>') + '</tbody>' +
      '<tfoot><tr><th>Daily Total</th>' + footCells + '<th class="sz-num">' + esc(fmtHm(weekTotal)) + '</th></tr></tfoot>' +
      '</table></div>';
  }

  function loadTeam() {
    var host = el('sz-time-team-box');
    if (!host) return;
    host.innerHTML = '<div class="sz-empty">Loading team timesheets...</div>';
    window.szFetch('/work/api/v3/time/team?week_start=' + encodeURIComponent(state.weekStart))
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, status: r.status, j: j }; }); })
      .then(function (res) {
        if (!res.ok || !res.j) {
          host.innerHTML = '<div class="sz-empty">' + esc((res.j && res.j.error) || 'Team view requires PM/HR access.') + '</div>';
          return;
        }
        var members = res.j.team || res.j.members || [];
        var rows = members.map(function (m) {
          var rt = m.running_timer;
          var rTitle = rt ? (rt.deliverable_title || rt.task_title || 'Active timer') : (m.running_title || '');
          var runningTxt = rTitle ? ('<span class="br-badge ok">▶ ' + esc(rTitle) + '</span>') : '<span style="color:var(--text-secondary);">Idle</span>';
          var wkStatus = m.timesheet_status || m.week_status || 'open';
          var appBtn = (m.timesheet_week_id && wkStatus === 'submitted')
            ? '<button type="button" class="br-btn br-btn-primary" data-approve-week="' + Number(m.timesheet_week_id) + '">Approve Week</button>'
            : '<span class="br-badge">' + esc(wkStatus) + '</span>';
          return '<tr>' +
            '<td><strong>' + esc(m.full_name) + '</strong></td>' +
            '<td>' + runningTxt + '</td>' +
            '<td class="sz-num">' + esc(Number(m.hours_today || 0).toFixed(2)) + 'h</td>' +
            '<td class="sz-num">' + esc(Number(m.hours_week || 0).toFixed(2)) + 'h</td>' +
            '<td>' + esc((m.missing_days || []).join(', ') || 'None') + '</td>' +
            '<td>' + appBtn + '</td>' +
          '</tr>';
        }).join('');
        host.innerHTML = '<div class="br-table-wrap"><table class="br-table">' +
          '<thead><tr><th>Member</th><th>Tracking Now</th><th class="sz-num">Today</th><th class="sz-num">This Week</th><th>Missing Days</th><th>Week Status</th></tr></thead>' +
          '<tbody>' + (rows || '<tr><td colspan="6" class="sz-empty">No team members found.</td></tr>') + '</tbody></table></div>';
      });
  }

  function loadReports() {
    var host = el('sz-time-reports-box');
    if (!host) return;
    host.innerHTML = '<div class="sz-empty">Loading time reports...</div>';
    var q = 'from=' + encodeURIComponent(state.reportFrom) + '&to=' + encodeURIComponent(state.reportTo);
    var csvBtn = el('sz-time-csv-link');
    if (csvBtn) csvBtn.href = '/work/api/v3/time/reports?' + q + '&format=csv';
    window.szFetch('/work/api/v3/time/reports?' + q + '&format=json')
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok || !res.j) {
          host.innerHTML = '<div class="sz-empty">' + esc((res.j && res.j.error) || 'Could not load reports.') + '</div>';
          return;
        }
        var d = res.j;
        var byClient = (d.by_client || []).map(function (c) {
          var rph = c.revenue_per_hour_bdt != null ? c.revenue_per_hour_bdt : c.revenue_per_hour;
          return '<tr><td>' + esc(c.company_name || c.client_name) + '</td><td class="sz-num">' + esc(Number(c.billable_hours || 0).toFixed(2)) + 'h</td><td class="sz-num">' + esc(Number(c.total_hours || 0).toFixed(2)) + 'h</td><td class="sz-num">' + esc(rph != null ? Number(rph).toFixed(2) : '—') + '</td></tr>';
        }).join('') || '<tr><td colspan="4" class="sz-empty">No client hours.</td></tr>';
        var byType = (d.by_work_type || []).map(function (w) {
          return '<tr><td>' + esc(w.work_type_label || w.label || w.work_type_key) + '</td><td class="sz-num">' + esc(Number(w.avg_actual_hours || 0).toFixed(2)) + 'h</td><td class="sz-num">' + esc(w.default_estimate_hours != null ? Number(w.default_estimate_hours).toFixed(2) + 'h' : '—') + '</td></tr>';
        }).join('') || '<tr><td colspan="3" class="sz-empty">No work type data.</td></tr>';
        var byPerson = (d.by_person || []).map(function (p) {
          return '<tr><td>' + esc(p.full_name) + '</td><td class="sz-num">' + esc(Number(p.tracked_hours || 0).toFixed(2)) + 'h</td><td class="sz-num">' + esc(Number(p.office_hours || 0).toFixed(2)) + 'h</td></tr>';
        }).join('') || '<tr><td colspan="3" class="sz-empty">No person hours.</td></tr>';
        var estAct = (d.estimate_vs_actual || []).slice(0, 25).map(function (e) {
          return '<tr><td>' + esc(e.title) + '</td><td class="sz-num">' + esc(Number(e.estimated_hours || 0).toFixed(2)) + 'h</td><td class="sz-num">' + esc(Number(e.actual_hours || 0).toFixed(2)) + 'h</td></tr>';
        }).join('') || '<tr><td colspan="3" class="sz-empty">No deliverables in window.</td></tr>';

        host.innerHTML =
          '<div class="sz-grid-2">' +
            '<div class="br-card"><h4>By Client</h4><div class="br-table-wrap"><table class="br-table"><thead><tr><th>Client</th><th class="sz-num">Billable</th><th class="sz-num">Total</th><th class="sz-num">Rev/Hr</th></tr></thead><tbody>' + byClient + '</tbody></table></div></div>' +
            '<div class="br-card"><h4>By Work Type</h4><div class="br-table-wrap"><table class="br-table"><thead><tr><th>Type</th><th class="sz-num">Avg Actual</th><th class="sz-num">Est</th></tr></thead><tbody>' + byType + '</tbody></table></div></div>' +
            '<div class="br-card"><h4>By Person</h4><div class="br-table-wrap"><table class="br-table"><thead><tr><th>Person</th><th class="sz-num">Tracked</th><th class="sz-num">Office</th></tr></thead><tbody>' + byPerson + '</tbody></table></div></div>' +
            '<div class="br-card"><h4>Estimate vs Actual</h4><div class="br-table-wrap"><table class="br-table"><thead><tr><th>Deliverable</th><th class="sz-num">Est</th><th class="sz-num">Actual</th></tr></thead><tbody>' + estAct + '</tbody></table></div></div>' +
          '</div>';
      });
  }

  function startLiveTimerTick() {
    var span = el('sz-time-live-elapsed');
    if (!span || !span.dataset.startedAt) return;
    var startMs = new Date(span.dataset.startedAt).getTime();
    if (isNaN(startMs)) return;
    function tick() {
      var diff = Math.max(0, Math.floor((Date.now() - startMs) / 1000));
      var h = Math.floor(diff / 3600);
      var m = Math.floor((diff % 3600) / 60);
      var s = diff % 60;
      span.textContent = (h < 10 ? '0' + h : h) + ':' + (m < 10 ? '0' + m : m) + ':' + (s < 10 ? '0' + s : s);
    }
    tick();
    setInterval(tick, 1000);
  }

  function initEvents() {
    // Tab switching
    document.addEventListener('click', function (ev) {
      var tab = ev.target.closest('.sz-time-tab');
      if (tab) {
        state.activeTab = tab.dataset.timeTab;
        document.querySelectorAll('.sz-time-tab').forEach(function (b) {
          var act = b === tab;
          b.classList.toggle('active', act);
          b.setAttribute('aria-selected', act ? 'true' : 'false');
        });
        document.querySelectorAll('.sz-time-panel').forEach(function (p) {
          p.classList.toggle('active', p.id === 'time-panel-' + state.activeTab);
        });
        if (state.activeTab === 'my-week') loadWeek();
        else if (state.activeTab === 'team') loadTeam();
        else if (state.activeTab === 'reports') loadReports();
        return;
      }

      var cellBtn = ev.target.closest('[data-time-cell]');
      if (cellBtn) {
        var modal = el('time-cell-modal');
        if (!modal) return;
        el('tc-title').textContent = cellBtn.dataset.label + ' — ' + cellBtn.dataset.date;
        el('tc-date').value = cellBtn.dataset.date;
        el('tc-deliv-id').value = cellBtn.dataset.delivId || '';
        el('tc-task-id').value = cellBtn.dataset.taskId || '';
        el('tc-minutes').value = '60';
        el('tc-note').value = '';
        modal.classList.add('open');
        return;
      }

      var editBtn = ev.target.closest('.edit-entry-btn');
      if (editBtn) {
        var em = el('time-edit-modal');
        if (!em) return;
        el('te-entry-id').value = editBtn.dataset.id;
        el('te-started').value = dhakaInputValue(editBtn.dataset.started);
        el('te-ended').value = dhakaInputValue(editBtn.dataset.ended);
        el('te-billable').value = editBtn.dataset.billable === 'false' ? 'false' : 'true';
        el('te-note').value = editBtn.dataset.note || '';
        el('te-reason').value = '';
        em.classList.add('open');
        return;
      }

      var appBtn = ev.target.closest('[data-approve-week]');
      if (appBtn) {
        window.szFetch('/work/api/v3/timesheets/' + encodeURIComponent(appBtn.dataset.approveWeek) + '/approve', {
          method: 'POST', body: '{}'
        }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast((res.j && res.j.error) || 'Approval failed', 'error');
            toast('Timesheet week approved');
            loadTeam();
          });
      }
    });

    var prevBtn = el('sz-time-prev-week');
    var nextBtn = el('sz-time-next-week');
    var curBtn = el('sz-time-cur-week');
    if (prevBtn) prevBtn.addEventListener('click', function () { state.weekStart = shiftIsoDate(state.weekStart, -7); loadWeek(); });
    if (nextBtn) nextBtn.addEventListener('click', function () { state.weekStart = shiftIsoDate(state.weekStart, 7); loadWeek(); });
    if (curBtn) curBtn.addEventListener('click', function () { state.weekStart = currentMondayIso(); loadWeek(); });

    var subBtn = el('sz-time-submit-week');
    if (subBtn) {
      subBtn.addEventListener('click', function () {
        window.szFetch('/work/api/v3/timesheets/submit', {
          method: 'POST', body: JSON.stringify({ week_start: state.weekStart })
        }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast((res.j && res.j.error) || 'Submit failed', 'error');
            toast('Week submitted');
            loadWeek();
          });
      });
    }

    var tcForm = el('time-cell-form');
    if (tcForm) {
      tcForm.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var dStr = el('tc-date').value;
        var mins = Math.max(1, Math.min(720, Number(el('tc-minutes').value || 60)));
        var startIso = dStr + 'T10:00:00+06:00';
        var endDt = new Date(new Date(startIso).getTime() + mins * 60000);
        window.szFetch('/work/api/time-entries', {
          method: 'POST',
          body: JSON.stringify({
            deliverable_id: el('tc-deliv-id').value ? Number(el('tc-deliv-id').value) : null,
            internal_task_id: el('tc-task-id').value ? Number(el('tc-task-id').value) : null,
            started_at: startIso,
            ended_at: endDt.toISOString(),
            is_billable: true,
            note: el('tc-note').value
          })
        }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast((res.j && res.j.error) || 'Failed to log time', 'error');
            el('time-cell-modal').classList.remove('open');
            toast('Time logged');
            loadWeek();
          });
      });
    }

    var teForm = el('time-edit-form');
    if (teForm) {
      teForm.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var eid = el('te-entry-id').value;
        var body = {
          started_at: el('te-started').value + '+06:00',
          ended_at: el('te-ended').value + '+06:00',
          is_billable: el('te-billable').value === 'true',
          note: el('te-note').value,
          reason: el('te-reason').value.trim()
        };
        window.szFetch('/work/api/v3/time/entries/' + encodeURIComponent(eid), {
          method: 'PATCH', body: JSON.stringify(body)
        }).then(function (r) { return r.json().then(function (j) { return { status: r.status, ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast((res.j && res.j.error) || 'Edit failed', 'error');
            el('time-edit-modal').classList.remove('open');
            if (res.status === 202) toast('Older/closed week edit queued for approval', 'warn');
            else { toast('Time entry replaced'); location.reload(); }
          });
      });
    }

    var repFilter = el('sz-time-report-filter');
    if (repFilter) {
      repFilter.addEventListener('submit', function (ev) {
        ev.preventDefault();
        state.reportFrom = el('sz-time-rep-from').value;
        state.reportTo = el('sz-time-rep-to').value;
        loadReports();
      });
    }

    // Keep v2 timer/manual/void listeners intact
    var startBtn = el('start-timer-btn');
    if (startBtn) {
      startBtn.addEventListener('click', function () {
        var did = el('timer-deliv-select').value;
        var tid = el('timer-task-select').value;
        if (!did && !tid) return toast('Select a deliverable or task first', 'error');
        window.szFetch('/work/api/timer/start', {
          method: 'POST',
          body: JSON.stringify({
            deliverable_id: did ? Number(did) : null,
            internal_task_id: tid ? Number(tid) : null
          })
        }).then(function (r) { return r.json(); }).then(function (d) {
          if (d.ok) { toast('Timer started'); location.reload(); }
          else toast(d.error || 'Error', 'error');
        });
      });
    }

    var stopBtn = el('stop-timer-btn');
    if (stopBtn) {
      stopBtn.addEventListener('click', function () {
        window.szFetch('/work/api/timer/stop', { method: 'POST', body: '{}' })
          .then(function (r) { return r.json(); }).then(function (d) {
            if (d.ok) { toast('Timer stopped'); location.reload(); }
            else toast(d.error || 'Error', 'error');
          });
      });
    }

    var form = el('manual-time-form');
    if (form) {
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        var f = this;
        var mins = Math.max(1, Math.min(720, Number(f.duration_minutes.value || 30)));
        var endDt = new Date();
        var startDt = new Date(endDt.getTime() - mins * 60000);
        window.szFetch('/work/api/time-entries', {
          method: 'POST',
          body: JSON.stringify({
            deliverable_id: f.deliverable_id.value ? Number(f.deliverable_id.value) : null,
            internal_task_id: f.internal_task_id.value ? Number(f.internal_task_id.value) : null,
            started_at: startDt.toISOString(),
            ended_at: endDt.toISOString(),
            is_billable: f.is_billable.value === 'true',
            note: f.notes.value
          })
        }).then(function (r) { return r.json(); }).then(function (d) {
          if (d.ok) { toast('Time logged'); location.reload(); }
          else toast(d.error || 'Error', 'error');
        });
      });
    }

    document.querySelectorAll('.void-entry-btn').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var reason = window.prompt('Reason to void this time entry:', 'Duplicate entry');
        if (!reason) return;
        window.szFetch('/work/api/time-entries/' + btn.getAttribute('data-id') + '/void', {
          method: 'POST',
          body: JSON.stringify({ reason: reason })
        }).then(function (r) { return r.json(); }).then(function (d) {
          if (d.ok) { toast('Entry voided'); location.reload(); }
          else toast(d.error || 'Error', 'error');
        });
      });
    });
  }

  function boot() {
    if (!el('sz-time-v3-root')) return;
    state.weekStart = currentMondayIso();
    state.reportTo = new Date().toISOString().slice(0, 10);
    state.reportFrom = shiftIsoDate(state.reportTo, -30);
    if (el('sz-time-rep-from')) el('sz-time-rep-from').value = state.reportFrom;
    if (el('sz-time-rep-to')) el('sz-time-rep-to').value = state.reportTo;
    initEvents();
    startLiveTimerTick();
    loadWeek();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
}());
