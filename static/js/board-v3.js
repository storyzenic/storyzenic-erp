/* StoryZenic Digital ERP v3 Phase 1 — ClickUp-Parity Board v3 & Wide Task View
 * Zero inline handlers (CSP script-src-attr 'none'). Uses window.szFetch, window.szEsc, window.szToast.
 */
(function () {
  'use strict';

  var STATUS_ORDER = [
    'to_do', 'awaiting_assets', 'in_progress', 'in_review', 'in_revision',
    'delivered', 'client_feedback', 'completed', 'rejected', 'on_hold'
  ];
  var COLLAPSED_DEFAULT = { completed: true, rejected: true };
  var PRIO_LABELS = { 1: 'P1 Urgent', 2: 'P2 High', 3: 'P3 Normal', 4: 'P4 Low' };
  var REVISION_CAUSES = [
    ['editor_error', 'Editor error'],
    ['client_change', 'Client change'],
    ['scope_change', 'Scope change'],
    ['technical', 'Technical'],
    ['other', 'Other']
  ];

  var state = {
    statuses: [],
    statusMap: {},
    workTypes: [],
    subtaskTypes: [],
    tags: [],
    editors: [],
    clients: [],
    projects: [],
    items: [],
    wipLimits: {},
    transitionRules: [],
    savedViews: [],
    currentEmployeeId: null,
    canEdit: true,
    canApprove: false,
    canCreate: false,
    activeView: 'board',
    groupBy: 'status',
    swimlanes: false,
    mobileCol: 'to_do',
    collapsedCols: Object.assign({}, COLLAPSED_DEFAULT),
    selectedIds: new Set(),
    lastSelectedId: null,
    filters: {
      me: false,
      assignee: '',
      client: '',
      workType: '',
      priority: '',
      due: '',
      tag: '',
      overdueSubtasks: false,
      q: ''
    },
    activeTaskId: null,
    activeTaskDetail: null,
    activityFilter: 'all',
    pendingTransition: null,
    quickPicker: null,
    dragId: null,
    pickedCardId: null,
    pickedTargetCol: null,
    refreshTimer: null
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

  function statusLabel(key) {
    var st = state.statusMap[key];
    return st ? st.label : String(key || '').replace(/_/g, ' ').toUpperCase();
  }

  function fmtDurationMins(mins) {
    var m = Math.max(0, Math.round(Number(mins || 0)));
    if (m < 60) return m + 'm';
    var h = Math.floor(m / 60);
    var r = m % 60;
    return r ? (h + 'h ' + r + 'm') : (h + 'h');
  }

  function fmtDueShort(iso) {
    if (!iso) return { text: 'No due', cls: '' };
    var dt = new Date(iso);
    if (isNaN(dt.getTime())) return { text: String(iso).slice(0, 10), cls: '' };
    var now = new Date();
    var diffMs = dt.getTime() - now.getTime();
    var cls = '';
    if (diffMs < 0) cls = 'overdue';
    else if (diffMs <= 86400000) cls = 'soon';
    var txt = new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Dhaka', day: 'numeric', month: 'short'
    }).format(dt);
    return { text: txt, cls: cls };
  }

  function fmtDhakaDateTime(iso) {
    if (!iso) return '';
    var dt = new Date(iso);
    if (isNaN(dt.getTime())) return String(iso);
    return new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Dhaka', day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit'
    }).format(dt);
  }

  function dhakaLocalInput(iso) {
    if (!iso) return '';
    var dt = new Date(iso);
    if (isNaN(dt.getTime())) return '';
    var p = {};
    new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Dhaka', year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', hourCycle: 'h23'
    }).formatToParts(dt).forEach(function (part) { p[part.type] = part.value; });
    return p.year + '-' + p.month + '-' + p.day + 'T' + p.hour + ':' + p.minute;
  }

  function initials(name) {
    var s = String(name || '').trim();
    if (!s) return '—';
    var parts = s.split(/\s+/);
    if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
    return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
  }

  function normalizeItem(raw) {
    var item = Object.assign({}, raw);
    item.status = item.status || 'to_do';
    item.company_name = item.company_name || item.client_name || '';
    item.task_code = item.task_code || ((item.client_prefix ? item.client_prefix + ' #' + item.seq : '') || ('#' + item.id));
    if (item.tracked_minutes == null && item.logged_hours != null) {
      item.tracked_minutes = Math.round(Number(item.logged_hours) * 60);
    }
    item.tags = Array.isArray(item.tags) ? item.tags : [];
    return item;
  }

  function loadBoot() {
    var bootEl = el('sz-b3-boot');
    if (bootEl) {
      try {
        var b = JSON.parse(bootEl.textContent || '{}');
        if (b.statuses) state.statuses = b.statuses;
        if (b.workTypes) state.workTypes = b.workTypes;
        if (b.subtaskTypes) state.subtaskTypes = b.subtaskTypes;
        if (b.tags) state.tags = b.tags;
        if (b.editors) state.editors = b.editors;
        if (b.clients) state.clients = b.clients;
        if (b.projects) state.projects = b.projects;
        if (b.wipLimits) state.wipLimits = b.wipLimits;
        if (b.savedViews) state.savedViews = b.savedViews;
        if (b.items) state.items = b.items.map(normalizeItem);
        if (b.activeView) state.activeView = b.activeView;
        state.currentEmployeeId = b.currentEmployeeId || null;
        state.canEdit = !!b.canEdit;
        state.canApprove = !!b.canApprove;
        state.canCreate = !!b.canCreate;
      } catch (e) {}
    }
    rebuildStatusMap();
  }

  function rebuildStatusMap() {
    var map = {};
    if (!state.statuses || !state.statuses.length) {
      state.statuses = STATUS_ORDER.map(function (k, idx) {
        return { key: k, label: k.replace(/_/g, ' ').toUpperCase(), sort_order: idx + 1 };
      });
    }
    state.statuses.forEach(function (s) { map[s.key] = s; });
    state.statusMap = map;
  }

  function filteredItems() {
    var f = state.filters;
    var now = new Date();
    var todayEnd = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 23, 59, 59);
    var weekEnd = new Date(now.getTime() + 7 * 86400000);

    return state.items.filter(function (it) {
      if (f.me && state.currentEmployeeId && Number(it.assigned_editor_id) !== Number(state.currentEmployeeId)) return false;
      if (f.assignee && String(it.assigned_editor_id || '') !== String(f.assignee)) return false;
      if (f.client && String(it.client_id || '') !== String(f.client)) return false;
      if (f.workType && String(it.work_type_key || '') !== String(f.workType)) return false;
      if (f.priority && String(it.priority || '') !== String(f.priority)) return false;
      if (f.tag) {
        var hasTag = (it.tags || []).some(function (t) {
          return String(t.slug || t.name || t) === String(f.tag) || String(t.id || '') === String(f.tag);
        });
        if (!hasTag) return false;
      }
      if (f.overdueSubtasks && !it.has_overdue_subtasks && !(Number(it.overdue_subtasks || 0) > 0)) return false;
      if (f.due) {
        var d = it.due_at ? new Date(it.due_at) : null;
        if (f.due === 'no_due' && d) return false;
        if (f.due === 'overdue' && (!d || d >= now || it.status === 'completed' || it.status === 'rejected')) return false;
        if (f.due === 'today' && (!d || d > todayEnd)) return false;
        if (f.due === 'this_week' && (!d || d > weekEnd)) return false;
      }
      if (f.q) {
        var q = f.q.toLowerCase();
        var hay = (String(it.title || '') + ' ' + String(it.task_code || '') + ' ' + String(it.company_name || '') + ' ' + String(it.editor_name || '')).toLowerCase();
        if (hay.indexOf(q) < 0) return false;
      }
      return true;
    });
  }

  function weekBucket(iso) {
    if (!iso) return { key: 'no_due', label: 'No Due Date' };
    var d = new Date(iso);
    if (isNaN(d.getTime())) return { key: 'no_due', label: 'No Due Date' };
    var day = d.getDay();
    var diff = (day === 0 ? -6 : 1) - day;
    var mon = new Date(d.getFullYear(), d.getMonth(), d.getDate() + diff);
    var lbl = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short' }).format(mon);
    return { key: mon.toISOString().slice(0, 10), label: 'Week of ' + lbl };
  }

  function groupItems(items) {
    var g = state.groupBy;
    if (g === 'status') {
      return STATUS_ORDER.map(function (sk) {
        return {
          key: sk,
          label: statusLabel(sk),
          statusKey: sk,
          items: items.filter(function (it) { return it.status === sk; })
        };
      });
    }
    var groupsMap = {};
    var order = [];
    items.forEach(function (it) {
      var k, lbl;
      if (g === 'assignee') {
        k = it.assigned_editor_id ? String(it.assigned_editor_id) : 'unassigned';
        lbl = it.editor_name || 'Unassigned';
      } else if (g === 'client') {
        k = it.client_id ? String(it.client_id) : 'none';
        lbl = it.company_name || 'No Client';
      } else if (g === 'priority') {
        var p = Number(it.priority || 3);
        k = 'p' + p;
        lbl = PRIO_LABELS[p] || ('P' + p);
      } else {
        var wb = weekBucket(it.due_at);
        k = wb.key;
        lbl = wb.label;
      }
      if (!groupsMap[k]) {
        groupsMap[k] = { key: k, label: lbl, statusKey: null, items: [] };
        order.push(k);
      }
      groupsMap[k].items.push(it);
    });
    return order.map(function (k) { return groupsMap[k]; });
  }

  function cardHtml(it, opts) {
    opts = opts || {};
    var isSelected = state.selectedIds.has(Number(it.id));
    var due = fmtDueShort(it.due_at);
    var closed = it.status === 'completed' || it.status === 'rejected';
    var dueCls = closed ? '' : due.cls;
    var prio = Number(it.priority || 3);
    var subTotal = Number(it.subtask_total || 0);
    var subDone = Number(it.subtask_done || 0);
    var tracked = fmtDurationMins(it.tracked_minutes || 0);
    var running = !!it.running_timer_mine;

    var badges = '';
    if (Number(it.revision_count || 0) > 0 || it.overage_blocked) {
      badges += '<span class="sz-b3-cond-badge rev">R' + Number(it.revision_count || 0) + '/' + Number(it.included_revisions_snapshot || 0) + '</span>';
    }
    if (!closed && (it.sla_state === 'at_risk' || it.sla_state === 'overdue' || it.sla_status === 'at_risk' || it.sla_status === 'overdue')) {
      badges += '<span class="sz-b3-cond-badge risk">' + ((it.sla_state === 'overdue' || it.sla_status === 'overdue') ? 'Overdue' : 'At risk') + '</span>';
    }
    if (it.overage_blocked || (it.extra_revision_overage_flagged && !it.extra_revision_approved)) {
      badges += '<span class="sz-b3-cond-badge overage">Overage</span>';
    }
    if (it.is_blocked) {
      badges += '<span class="sz-b3-cond-badge blocked">Blocked</span>';
    }

    var statusChip = opts.showStatus ? '<span class="sz-status-chip" data-status="' + esc(it.status) + '">' + esc(statusLabel(it.status)) + '</span>' : '';

    return '<article class="sz-b3-card' + (isSelected ? ' selected' : '') + '" tabindex="0" draggable="true"' +
      ' data-deliv-id="' + Number(it.id) + '" data-status="' + esc(it.status) + '" aria-label="' + esc(it.task_code + ' ' + it.title) + '">' +
      '<div class="sz-b3-card-head">' +
        '<span class="sz-b3-code">' + esc(it.task_code) + '</span>' +
        statusChip +
      '</div>' +
      '<button type="button" class="sz-b3-card-title-btn" data-b3-open="' + Number(it.id) + '">' + esc(it.title) + '</button>' +
      '<div class="sz-b3-client">' + esc(it.company_name) + '</div>' +
      '<div class="sz-b3-meta-row">' +
        '<div class="sz-b3-meta-left">' +
          '<span class="sz-b3-avatar" title="' + esc(it.editor_name || 'Unassigned') + '">' + esc(initials(it.editor_name)) + '</span>' +
          '<span class="sz-b3-due ' + dueCls + '">' + esc(due.text) + '</span>' +
          '<span class="sz-b3-prio" data-prio="' + prio + '" title="Priority P' + prio + '">⚑ P' + prio + '</span>' +
        '</div>' +
        '<div class="sz-b3-meta-right">' +
          (subTotal > 0 ? '<span title="Subtasks">' + subDone + '/' + subTotal + '</span>' : '') +
          '<button type="button" class="sz-b3-timer-btn' + (running ? ' running' : '') + '" data-b3-timer="' + Number(it.id) + '" data-running="' + (running ? '1' : '0') + '" title="' + (running ? 'Stop timer' : 'Start timer') + '">' +
            (running ? '■ ' : '▶ ') + esc(tracked) +
          '</button>' +
        '</div>' +
      '</div>' +
      (badges ? '<div class="sz-b3-badges">' + badges + '</div>' : '') +
    '</article>';
  }

  function renderMobileColNav(groups) {
    var nav = el('sz-b3-mobile-col-nav');
    if (!nav) return;
    if (state.groupBy !== 'status') {
      nav.innerHTML = '';
      return;
    }
    nav.innerHTML = groups.map(function (grp) {
      var active = grp.key === state.mobileCol;
      return '<button type="button" class="sz-tab' + (active ? ' active' : '') + '" data-b3-mcol="' + esc(grp.key) + '">' +
        '<span class="sz-status-dot" data-status="' + esc(grp.key) + '"></span> ' +
        esc(grp.label) + ' (' + grp.items.length + ')</button>';
    }).join('');
  }

  function renderBoardView() {
    var host = el('sz-b3-board');
    if (!host) return;
    var items = filteredItems();
    var groups = groupItems(items);
    renderMobileColNav(groups);

    if (state.swimlanes && state.groupBy === 'status') {
      // Optional swimlanes by assignee
      var assignees = [];
      var seenA = {};
      items.forEach(function (it) {
        var ak = it.assigned_editor_id ? String(it.assigned_editor_id) : 'unassigned';
        if (!seenA[ak]) { seenA[ak] = true; assignees.push({ key: ak, name: it.editor_name || 'Unassigned' }); }
      });
      if (!assignees.length) assignees.push({ key: 'all', name: 'All' });
      var swimHtml = '';
      assignees.forEach(function (asgn) {
        var rowItems = items.filter(function (it) {
          var ak = it.assigned_editor_id ? String(it.assigned_editor_id) : 'unassigned';
          return asgn.key === 'all' || ak === asgn.key;
        });
        swimHtml += '<div class="br-card" style="margin-bottom:12px;padding:10px;"><div style="font-weight:700;font-size:13px;margin-bottom:8px;">' + esc(asgn.name) + ' (' + rowItems.length + ')</div>' +
          renderColumnsHtml(groupItems(rowItems), true) + '</div>';
      });
      host.innerHTML = swimHtml;
    } else {
      host.innerHTML = renderColumnsHtml(groups, false);
    }
    bindDragAndDrop();
  }

  function renderColumnsHtml(groups, insideSwimlane) {
    var html = '<div class="sz-b3-board-wrap">';
    groups.forEach(function (grp) {
      var isStatus = state.groupBy === 'status';
      var sk = grp.statusKey;
      var collapsed = isStatus && !!state.collapsedCols[grp.key];
      var mobileHidden = isStatus && grp.key !== state.mobileCol ? ' mobile-hidden' : '';
      var wipLim = isStatus ? state.wipLimits[grp.key] : null;
      var atWip = wipLim && grp.items.length >= Number(wipLim);

      if (collapsed && !insideSwimlane) {
        html += '<section class="sz-b3-col sz-b3-col-collapsed' + mobileHidden + '" data-col-status="' + esc(grp.key) + '">' +
          '<button type="button" class="sz-b3-strip-btn" data-b3-toggle-col="' + esc(grp.key) + '" aria-expanded="false" title="Click to expand ' + esc(grp.label) + '">' +
            '<span class="sz-status-dot" data-status="' + esc(sk) + '"></span>' +
            '<span>' + esc(grp.label) + '</span>' +
            '<span class="br-badge">' + grp.items.length + '</span>' +
          '</button>' +
        '</section>';
        return;
      }

      var countText = wipLim ? (grp.items.length + ' / ' + wipLim) : String(grp.items.length);
      html += '<section class="sz-b3-col' + mobileHidden + '" data-col-key="' + esc(grp.key) + '"' + (sk ? ' data-col-status="' + esc(sk) + '"' : '') + '>' +
        '<header class="sz-b3-col-head">' +
          '<div class="sz-b3-col-title">' +
            (sk ? '<span class="sz-status-dot" data-status="' + esc(sk) + '"></span>' : '') +
            '<span>' + esc(grp.label) + '</span>' +
          '</div>' +
          '<div style="display:flex;align-items:center;gap:4px;">' +
            '<span class="br-badge' + (atWip ? ' warn' : '') + '">' + esc(countText) + '</span>' +
            (isStatus && (grp.key === 'completed' || grp.key === 'rejected')
              ? '<button type="button" class="br-btn" style="height:24px;padding:0 6px;font-size:11px;" data-b3-toggle-col="' + esc(grp.key) + '" title="Collapse">–</button>'
              : '') +
          '</div>' +
        '</header>' +
        '<div class="sz-b3-col-cards">' +
          (grp.items.map(function (it) { return cardHtml(it, { showStatus: !isStatus }); }).join('') || '<div class="sz-empty" style="padding:14px 6px;font-size:12px;">No tasks</div>') +
        '</div>' +
        (isStatus && state.canCreate && grp.key !== 'completed' && grp.key !== 'rejected'
          ? '<div class="sz-b3-quick-slot" data-quick-slot="' + esc(grp.key) + '">' +
              '<button type="button" class="sz-b3-quick-add-btn" data-b3-quick-open="' + esc(grp.key) + '">+ Add task</button>' +
            '</div>'
          : '') +
      '</section>';
    });
    html += '</div>';
    return html;
  }

  function renderListView() {
    var host = el('sz-b3-list');
    if (!host) return;
    var groups = groupItems(filteredItems());
    host.innerHTML = groups.map(function (grp) {
      var rows = grp.items.map(function (it) {
        var due = fmtDueShort(it.due_at);
        var running = !!it.running_timer_mine;
        return '<div class="sz-b3-list-row" data-deliv-id="' + Number(it.id) + '">' +
          '<div style="display:flex;align-items:center;gap:8px;min-width:0;flex:1 1 260px;">' +
            '<span class="sz-b3-code">' + esc(it.task_code) + '</span>' +
            '<button type="button" class="sz-b3-card-title-btn" style="width:auto;" data-b3-open="' + Number(it.id) + '">' + esc(it.title) + '</button>' +
            '<span style="font-size:12px;color:var(--text-secondary);">' + esc(it.company_name) + '</span>' +
          '</div>' +
          '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">' +
            '<span class="sz-status-chip" data-status="' + esc(it.status) + '">' + esc(statusLabel(it.status)) + '</span>' +
            '<span class="sz-b3-avatar">' + esc(initials(it.editor_name)) + '</span>' +
            '<span class="sz-b3-due ' + due.cls + '">' + esc(due.text) + '</span>' +
            '<span class="sz-b3-prio" data-prio="' + Number(it.priority || 3) + '">P' + Number(it.priority || 3) + '</span>' +
            '<button type="button" class="sz-b3-timer-btn' + (running ? ' running' : '') + '" data-b3-timer="' + Number(it.id) + '" data-running="' + (running ? '1' : '0') + '">' + (running ? '■ ' : '▶ ') + esc(fmtDurationMins(it.tracked_minutes || 0)) + '</button>' +
          '</div>' +
        '</div>';
      }).join('') || '<div class="sz-empty" style="padding:10px;">Empty</div>';
      return '<details class="br-card sz-b3-list-group" open>' +
        '<summary style="cursor:pointer;font-weight:700;font-size:13px;display:flex;align-items:center;gap:8px;">' +
          (grp.statusKey ? '<span class="sz-status-dot" data-status="' + esc(grp.statusKey) + '"></span>' : '') +
          '<span>' + esc(grp.label) + '</span><span class="br-badge">' + grp.items.length + '</span>' +
        '</summary>' +
        '<div style="margin-top:8px;display:flex;flex-direction:column;gap:6px;">' + rows + '</div>' +
      '</details>';
    }).join('');
  }

  function renderTableView() {
    var tbody = el('sz-b3-table-body');
    if (!tbody) return;
    var items = filteredItems();
    tbody.innerHTML = items.map(function (it) {
      var due = fmtDueShort(it.due_at);
      var statusOpts = state.statuses.map(function (s) {
        return '<option value="' + esc(s.key) + '"' + (s.key === it.status ? ' selected' : '') + '>' + esc(s.label) + '</option>';
      }).join('');
      var prioOpts = [1, 2, 3, 4].map(function (p) {
        return '<option value="' + p + '"' + (Number(it.priority || 3) === p ? ' selected' : '') + '>P' + p + '</option>';
      }).join('');
      return '<tr>' +
        '<td><span class="sz-b3-code">' + esc(it.task_code) + '</span></td>' +
        '<td><button type="button" class="sz-b3-card-title-btn" data-b3-open="' + Number(it.id) + '">' + esc(it.title) + '</button></td>' +
        '<td>' + esc(it.company_name) + '</td>' +
        '<td>' + esc(it.editor_name || 'Unassigned') + '</td>' +
        '<td><span class="sz-status-chip" data-status="' + esc(it.status) + '">' + esc(statusLabel(it.status)) + '</span> ' +
          '<select class="br-select" style="width:auto;min-height:30px;padding:2px 6px;font-size:11.5px;margin-top:4px;" aria-label="Change status" data-b3-table-status="' + Number(it.id) + '">' + statusOpts + '</select></td>' +
        '<td><select class="br-select" style="width:70px;min-height:30px;padding:2px 6px;font-size:12px;" aria-label="Change priority" data-b3-table-prio="' + Number(it.id) + '">' + prioOpts + '</select></td>' +
        '<td class="sz-b3-due ' + due.cls + '">' + esc(due.text) + '</td>' +
        '<td style="font-family:var(--font-mono);">' + esc(fmtDurationMins(it.tracked_minutes || 0)) + '</td>' +
      '</tr>';
    }).join('') || '<tr><td colspan="8" class="sz-empty">No matching deliverables.</td></tr>';
  }

  function renderCalendarView() {
    var tbody = el('sz-b3-calendar-body');
    if (!tbody) return;
    var items = filteredItems().slice().sort(function (a, b) {
      return String(a.due_at || '9999').localeCompare(String(b.due_at || '9999'));
    });
    tbody.innerHTML = items.map(function (it) {
      return '<tr>' +
        '<td style="font-family:var(--font-mono);">' + esc(fmtDhakaDateTime(it.due_at) || 'No due') + '</td>' +
        '<td><span class="sz-b3-code">' + esc(it.task_code) + '</span> <button type="button" class="sz-b3-card-title-btn" style="display:inline;width:auto;" data-b3-open="' + Number(it.id) + '">' + esc(it.title) + '</button></td>' +
        '<td>' + esc(it.company_name) + '</td>' +
        '<td>' + esc(it.editor_name || 'Unassigned') + '</td>' +
        '<td><span class="sz-status-chip" data-status="' + esc(it.status) + '">' + esc(statusLabel(it.status)) + '</span></td>' +
      '</tr>';
    }).join('') || '<tr><td colspan="5" class="sz-empty">No deliverables match filters.</td></tr>';
  }

  function renderGanttView() {
    var panel = el('tab-v3-gantt');
    var gc = el('gantt-v3-container');
    if (!panel || !gc || !panel.classList.contains('active') || !window.szRenderGantt) return;
    var items = filteredItems().map(function (it) {
      return Object.assign({}, it, { kind: 'deliverable', stage: it.status });
    });
    window.szRenderGantt(gc, {
      items: items,
      dependencies: window.WORK_DEPS || [],
      holidays: window.HOLIDAYS || [],
      onRescheduleRequest: function (item, newDateIso) {
        window.szFetch('/work/api/dependencies/preview-cascade', {
          method: 'POST',
          body: JSON.stringify({ kind: 'deliverable', id: item.id, new_due_on: newDateIso })
        }).then(function (r) { return r.json(); }).then(function (res) {
          if (!res.ok) return toast(res.error || 'Cannot preview cascade', 'error');
          window.pendingV3Cascade = { kind: 'deliverable', id: item.id, new_due_on: newDateIso, confirm: true };
          el('cascade-summary').textContent = 'Rescheduling ' + (item.title || '') + ' to ' + newDateIso + ' shifts ' + (res.changes || []).length + ' item(s).';
          el('cascade-list').innerHTML = (res.changes || []).map(function (c) {
            return '<div style="padding:6px 8px;background:var(--bg-canvas);border-radius:6px;font-size:12px;">' +
              esc(c.title || (c.kind + ' #' + c.id)) + ': ' + esc(c.old_due_on || '') + ' → <strong>' + esc(c.new_due_on) + '</strong></div>';
          }).join('') || '<div style="font-size:12px;color:var(--text-muted);">No downstream items affected.</div>';
          el('cascade-modal').classList.add('open');
        });
      }
    });
  }

  function renderWorkloadTab() {
    var box = el('sz-b3-workload-box');
    if (!box) return;
    box.innerHTML = '<div class="sz-empty">Loading workload summary...</div>';
    window.szFetch('/capacity/api/v3/workload?mode=2w')
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok || !res.j) {
          box.innerHTML = '<div class="sz-empty">Open <a href="/capacity">Workload</a> for the full team schedule.</div>';
          return;
        }
        var d = res.j;
        var rows = (d.people || d.rows || []).map(function (p) {
          var cells = (p.cells || []).slice(0, 5).map(function (c) {
            var band = c.band || 'low';
            return '<span class="sz-wl-cell" data-band="' + esc(band) + '" style="min-width:60px;min-height:34px;padding:3px 6px;">' +
              esc(Number(c.load_hours || 0).toFixed(1) + '/' + Number(c.capacity_hours || 0).toFixed(0) + 'h') + '</span>';
          }).join(' ');
          return '<tr><td><strong>' + esc(p.full_name || p.name) + '</strong></td><td><div style="display:flex;gap:4px;flex-wrap:wrap;">' + cells + '</div></td></tr>';
        }).join('');
        box.innerHTML = '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px;">' +
          '<strong>' + esc(d.free_capacity_summary || 'Next 2 weeks capacity snapshot') + '</strong>' +
          '<a class="br-btn br-btn-primary" href="/capacity">Open Full Workload View →</a></div>' +
          '<div class="br-table-wrap"><table class="br-table"><thead><tr><th>Member</th><th>Upcoming Days</th></tr></thead><tbody>' +
          (rows || '<tr><td colspan="2" class="sz-empty">No capacity rows.</td></tr>') + '</tbody></table></div>';
      }).catch(function () {
        box.innerHTML = '<div class="sz-empty"><a href="/capacity">Open Workload View →</a></div>';
      });
  }

  function renderActivityView() {
    var box = el('sz-b3-activity-feed');
    if (!box) return;
    var items = filteredItems().slice().sort(function (a, b) {
      return String(b.updated_at || b.created_at || '').localeCompare(String(a.updated_at || a.created_at || ''));
    }).slice(0, 40);
    box.innerHTML = items.map(function (it) {
      return '<div class="sz-b3-act-item">' +
        '<div class="sz-b3-act-meta"><span><strong class="sz-b3-code">' + esc(it.task_code) + '</strong> ' + esc(it.company_name) + '</span><span>' + esc(fmtDhakaDateTime(it.updated_at || it.due_at)) + '</span></div>' +
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
          '<button type="button" class="sz-b3-card-title-btn" style="width:auto;" data-b3-open="' + Number(it.id) + '">' + esc(it.title) + '</button>' +
          '<span class="sz-status-chip" data-status="' + esc(it.status) + '">' + esc(statusLabel(it.status)) + '</span>' +
        '</div>' +
      '</div>';
    }).join('') || '<div class="sz-empty">No recent activity.</div>';
  }

  function renderActiveView() {
    document.querySelectorAll('.sz-b3-vtab').forEach(function (b) {
      var act = b.dataset.b3View === state.activeView;
      b.classList.toggle('active', act);
      b.setAttribute('aria-selected', act ? 'true' : 'false');
    });
    document.querySelectorAll('.sz-b3-panel').forEach(function (p) {
      p.classList.toggle('active', p.id === 'tab-v3-' + state.activeView);
    });
    if (state.activeView === 'board') renderBoardView();
    else if (state.activeView === 'list') renderListView();
    else if (state.activeView === 'table') renderTableView();
    else if (state.activeView === 'calendar') renderCalendarView();
    else if (state.activeView === 'gantt') renderGanttView();
    else if (state.activeView === 'workload') renderWorkloadTab();
    else if (state.activeView === 'activity') renderActivityView();
    updateBulkBar();
  }

  function updateBulkBar() {
    var bar = el('sz-b3-bulk-bar');
    var cnt = el('sz-b3-bulk-count');
    if (!bar || !cnt) return;
    var n = state.selectedIds.size;
    cnt.textContent = n + ' selected';
    bar.classList.toggle('open', n > 0);
  }

  function fetchBoard(silent) {
    return window.szFetch('/production/api/v3/board')
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok || !res.j || !res.j.ok) return;
        var j = res.j;
        if (j.statuses) { state.statuses = j.statuses; rebuildStatusMap(); }
        if (j.work_types) state.workTypes = j.work_types;
        if (j.subtask_types) state.subtaskTypes = j.subtask_types;
        if (j.tags) state.tags = j.tags;
        if (j.wip_limits) state.wipLimits = j.wip_limits;
        if (j.transition_rules) state.transitionRules = j.transition_rules;
        if (j.saved_views) state.savedViews = j.saved_views;
        if (Array.isArray(j.items)) state.items = j.items.map(normalizeItem);
        populateFilterOptions();
        renderActiveView();
      }).catch(function () {
        if (!silent) toast('Could not refresh board', 'error');
      });
  }

  function populateFilterOptions() {
    var tagSel = el('b3-flt-tag');
    if (tagSel && state.tags.length) {
      var curT = tagSel.value;
      tagSel.innerHTML = '<option value="">All Tags</option>' + state.tags.map(function (t) {
        return '<option value="' + esc(t.slug || t.name) + '">' + esc(t.name) + '</option>';
      }).join('');
      tagSel.value = curT;
    }
    var wtSel = el('b3-flt-worktype');
    if (wtSel && state.workTypes.length) {
      var curW = wtSel.value;
      wtSel.innerHTML = '<option value="">All Types</option>' + state.workTypes.map(function (w) {
        return '<option value="' + esc(w.key) + '">' + esc(w.label) + '</option>';
      }).join('');
      wtSel.value = curW;
    }
  }

  /* ------------------------------------------------ Transitions & Prompts */
  function attemptTransition(delivId, toStatus, extraBody) {
    var item = state.items.find(function (x) { return Number(x.id) === Number(delivId); });
    if (!item) return;
    var prevStatus = item.status;
    if (prevStatus === toStatus && !extraBody) return;

    // Proactively prompt PM for revision_cause on delivered -> client_feedback / in_revision
    if (!extraBody && prevStatus === 'delivered' && (toStatus === 'client_feedback' || toStatus === 'in_revision') && state.canApprove) {
      openTransitionPrompt(delivId, prevStatus, toStatus, { needs_revision_cause: true, error: 'Select the client revision cause.' });
      return;
    }

    // Optimistic UI update
    item.status = toStatus;
    renderActiveView();

    var payload = Object.assign({ to_status: toStatus }, extraBody || {});
    window.szFetch('/production/api/v3/deliverables/' + encodeURIComponent(delivId) + '/transition', {
      method: 'POST',
      body: JSON.stringify(payload)
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) { return { status: r.status, ok: r.ok, j: j }; });
    }).then(function (res) {
      if (res.ok && res.j && res.j.ok) {
        if (res.j.deliverable) {
          var idx = state.items.findIndex(function (x) { return Number(x.id) === Number(delivId); });
          if (idx >= 0) state.items[idx] = normalizeItem(Object.assign({}, state.items[idx], res.j.deliverable));
        }
        toast('Moved to ' + statusLabel(toStatus));
        renderActiveView();
        if (Number(state.activeTaskId) === Number(delivId)) openTaskView(delivId);
        return;
      }

      // Revert optimistic move
      item.status = prevStatus;
      renderActiveView();

      var j = res.j || {};
      if (needsPromptForResponse(prevStatus, toStatus, j)) {
        openTransitionPrompt(delivId, prevStatus, toStatus, j);
        return;
      }
      toast(j.error || 'Transition blocked', 'error');
    }).catch(function () {
      item.status = prevStatus;
      renderActiveView();
      toast('Network error moving deliverable', 'error');
    });
  }

  function needsPromptForResponse(fromSt, toSt, j) {
    if (!j) return false;
    var code = String(j.code || '');
    if (code === 'footage_link_required' || code === 'review_link_required' ||
        code === 'final_link_required' || code === 'qc_blocked' ||
        code === 'reason_required' || code === 'wip_limit_exceeded' ||
        code === 'revision_cause_required' ||
        j.needs_footage_link || j.needs_review_link || j.needs_final_link ||
        j.needs_revision_cause || j.needs_reason || j.wip_limit_exceeded ||
        j.qc_gate_failed) {
      return true;
    }
    var msg = String(j.error || '').toLowerCase();
    return msg.indexOf('footage link') > -1 ||
      msg.indexOf('review link') > -1 ||
      (msg.indexOf('final') > -1 && msg.indexOf('link') > -1) ||
      msg.indexOf('qc') > -1 ||
      msg.indexOf('revision cause') > -1 ||
      msg.indexOf('wip limit') > -1 ||
      msg.indexOf('reason') > -1;
  }

  function openTransitionPrompt(delivId, fromSt, toSt, j) {
    var modal = el('b3-transition-modal');
    var fieldsBox = el('b3-trans-fields');
    var errBox = el('b3-trans-err');
    if (!modal || !fieldsBox) return;
    state.pendingTransition = { delivId: delivId, fromStatus: fromSt, toStatus: toSt, serverInfo: j };
    el('b3-trans-title').textContent = statusLabel(fromSt) + ' → ' + statusLabel(toSt);
    if (errBox) errBox.textContent = j.error || '';

    var code = String((j && j.code) || '');
    var msg = String((j && j.error) || '').toLowerCase();
    var html = '';
    if (code === 'footage_link_required' || j.needs_footage_link || (fromSt === 'awaiting_assets' && toSt === 'to_do') || msg.indexOf('footage') > -1) {
      html += '<div class="sz-field"><label for="b3-tr-link">Footage Link (https://...)*</label>' +
        '<input class="br-input" id="b3-tr-link" name="link_url" type="url" required placeholder="https://drive.google.com/..."></div>';
    }
    if (code === 'review_link_required' || j.needs_review_link || (fromSt === 'in_review' && toSt === 'delivered') || msg.indexOf('review link') > -1) {
      html += '<div class="sz-field"><label for="b3-tr-review-link">Review Link (Frame.io / Drive)*</label>' +
        '<input class="br-input" id="b3-tr-review-link" name="link_url" type="url" required placeholder="https://frame.io/..."></div>' +
        '<div class="sz-field"><label for="b3-tr-ver">Version Label</label>' +
        '<input class="br-input" id="b3-tr-ver" name="version_label" value="v1" placeholder="v1"></div>';
    }
    if (code === 'qc_blocked' || j.qc_gate_failed || msg.indexOf('qc') > -1) {
      html += '<div class="sz-edit-banner warn">3-pass QC checklist is incomplete. ' +
        (state.canApprove ? 'Enter a PM/Admin QC override reason (min 15 chars) to deliver anyway.' : 'Complete the QC checklist before delivering.') +
        '</div>' +
        (state.canApprove
          ? '<div class="sz-field"><label for="b3-tr-qc">QC Override Reason (15+ chars)</label>' +
            '<textarea class="br-textarea" id="b3-tr-qc" name="qc_override_reason" rows="2" placeholder="Explain why QC gate is overridden..."></textarea></div>'
          : '');
    }
    if (code === 'revision_cause_required' || j.needs_revision_cause || (fromSt === 'delivered' && (toSt === 'client_feedback' || toSt === 'in_revision')) || msg.indexOf('cause') > -1) {
      var itemObj = state.items.find(function (x) { return Number(x.id) === Number(delivId); }) || {};
      var typedSubs = itemObj.typed_subtasks || [];
      if (!typedSubs.length && state.activeTaskDetail && Number((state.activeTaskDetail.deliverable || {}).id) === Number(delivId)) {
        typedSubs = (state.activeTaskDetail.subtasks || []).filter(function (s) { return !!s.subtask_type_key; });
      }
      var faultSubHtml = typedSubs.map(function (s) {
        return '<label style="display:flex;align-items:center;gap:6px;font-size:12.5px;">' +
          '<input type="checkbox" name="fault_subtask_id" value="' + Number(s.id) + '"> ' +
          esc(s.title) + ' (' + esc(s.assignee_name || 'Unassigned') + ')</label>';
      }).join('');
      html += '<div class="sz-field"><label for="b3-tr-cause">Revision Cause*</label><select class="br-select" id="b3-tr-cause" name="revision_cause" required>' +
        REVISION_CAUSES.map(function (c) { return '<option value="' + c[0] + '">' + esc(c[1]) + '</option>'; }).join('') +
        '</select></div>' +
        '<div class="sz-field" id="b3-tr-fault-scope">' +
          '<label>Fault Scope (for Editor Error)</label>' +
          '<div style="display:flex;flex-direction:column;gap:5px;padding:8px;background:var(--bg-canvas);border-radius:6px;">' +
            '<label style="display:flex;align-items:center;gap:6px;font-size:12.5px;"><input type="checkbox" name="fault_main" value="1" checked> Main Assignee (' + esc(itemObj.editor_name || 'Main') + ')</label>' +
            faultSubHtml +
          '</div>' +
        '</div>' +
        '<div class="sz-field"><label for="b3-tr-rev-note">Revision Note</label><input class="br-input" id="b3-tr-rev-note" name="note" placeholder="Client feedback summary"></div>';
    }
    if (code === 'final_link_required' || j.needs_final_link || (toSt === 'completed' && msg.indexOf('final') > -1)) {
      html += '<div class="sz-field"><label for="b3-tr-final-link">Final Delivery Link (https://...)*</label>' +
        '<input class="br-input" id="b3-tr-final-link" name="link_url" type="url" required placeholder="https://drive.google.com/..."></div>';
    }
    if (code === 'wip_limit_exceeded' || j.wip_limit_exceeded || msg.indexOf('wip limit') > -1) {
      html += '<div class="sz-field"><label for="b3-tr-wip">WIP Limit Override Note*</label>' +
        '<input class="br-input" id="b3-tr-wip" name="note" required placeholder="Why move into full column"></div>';
    }
    if (code === 'reason_required' || j.needs_reason || toSt === 'rejected' || toSt === 'on_hold' || fromSt === 'completed' || fromSt === 'rejected' || msg.indexOf('reason') > -1) {
      html += '<div class="sz-field"><label for="b3-tr-reason">Reason*</label>' +
        '<textarea class="br-textarea" id="b3-tr-reason" name="reason" rows="2" required placeholder="Provide required reason..."></textarea></div>';
    }
    if (!html) {
      html = '<div class="sz-field"><label for="b3-tr-note">Note / Reason</label><input class="br-input" id="b3-tr-note" name="note"></div>';
    }
    fieldsBox.innerHTML = html;
    var causeSel = el('b3-tr-cause');
    var faultBox = el('b3-tr-fault-scope');
    if (causeSel && faultBox) {
      var syncFaultVis = function () {
        faultBox.style.display = (causeSel.value === 'editor_error') ? 'flex' : 'none';
      };
      syncFaultVis();
      causeSel.addEventListener('change', syncFaultVis);
    }
    modal.classList.add('open');
  }

  /* ------------------------------------------------ Drag and Drop */
  function bindDragAndDrop() {
    var host = el('sz-b3-board');
    if (!host) return;
    host.querySelectorAll('.sz-b3-card[draggable="true"]').forEach(function (card) {
      card.addEventListener('dragstart', function (ev) {
        state.dragId = Number(card.dataset.delivId);
        if (ev.dataTransfer) {
          ev.dataTransfer.effectAllowed = 'move';
          ev.dataTransfer.setData('text/plain', String(state.dragId));
        }
      });
      card.addEventListener('dragend', function () {
        state.dragId = null;
        host.querySelectorAll('.sz-b3-col.drag-over').forEach(function (c) { c.classList.remove('drag-over'); });
      });
    });
    host.querySelectorAll('.sz-b3-col[data-col-status]').forEach(function (col) {
      col.addEventListener('dragover', function (ev) {
        ev.preventDefault();
        col.classList.add('drag-over');
      });
      col.addEventListener('dragleave', function () { col.classList.remove('drag-over'); });
      col.addEventListener('drop', function (ev) {
        ev.preventDefault();
        col.classList.remove('drag-over');
        var id = state.dragId || Number(ev.dataTransfer && ev.dataTransfer.getData('text/plain'));
        if (!id) return;
        var destStatus = col.dataset.colStatus;
        var card = state.items.find(function (x) { return Number(x.id) === Number(id); });
        if (!card) return;
        if (card.status !== destStatus) {
          attemptTransition(id, destStatus);
        } else {
          var cardsWrap = col.querySelector('.sz-b3-col-cards');
          var targetCard = ev.target && ev.target.closest ? ev.target.closest('.sz-b3-card') : null;
          if (cardsWrap && targetCard && Number(targetCard.dataset.delivId) !== Number(id)) {
            var ids = Array.from(cardsWrap.querySelectorAll('.sz-b3-card')).map(function (c) { return Number(c.dataset.delivId); }).filter(function (x) { return x !== id; });
            var tidx = ids.indexOf(Number(targetCard.dataset.delivId));
            var beforeId = tidx > 0 ? ids[tidx - 1] : null;
            var afterId = ids[tidx] || null;
            window.szFetch('/work/api/rank', {
              method: 'PATCH',
              body: JSON.stringify({ kind: 'deliverable', id: id, before_id: beforeId, after_id: afterId })
            }).then(function () { fetchBoard(true); });
          }
        }
      });
    });
  }

  /* ------------------------------------------------ Wide Task View */
  function openTaskView(delivId) {
    var modal = el('b3-task-modal');
    if (!modal) return;
    state.activeTaskId = Number(delivId);
    modal.classList.add('open');
    el('b3-task-left').innerHTML = '<div class="sz-empty">Loading deliverable...</div>';
    el('b3-task-stream').innerHTML = '<div class="sz-empty">Loading activity...</div>';

    window.szFetch('/production/api/v3/deliverables/' + encodeURIComponent(delivId) + '/detail')
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok || !res.j) {
          el('b3-task-left').innerHTML = '<div class="sz-empty">Could not load deliverable detail.</div>';
          return;
        }
        state.activeTaskDetail = res.j;
        renderTaskDetail(res.j);
      });
  }

  function renderTaskDetail(data) {
    var d = data.deliverable || data;
    var links = data.links || [];
    var subtasks = data.subtasks || [];
    var checklists = Array.isArray(data.checklists) ? data.checklists : ((data.checklists && data.checklists.items) || data.checklist_items || []);
    var revisions = data.revisions || [];
    var cfObj = data.custom_fields || {};
    var customFields = Array.isArray(cfObj) ? cfObj : (cfObj.fields || []);
    var cfVals = Array.isArray(cfObj) ? {} : (cfObj.values || {});
    var tags = data.tags || [];
    var running = !!data.running_timer_mine || !!d.running_timer_mine;

    el('b3-task-code').textContent = d.task_code || ('#' + d.id);
    el('b3-task-title-display').textContent = d.title || ('Deliverable #' + d.id);
    var tBtn = el('b3-task-timer-btn');
    if (tBtn) {
      tBtn.dataset.running = running ? '1' : '0';
      tBtn.textContent = (running ? '■ Stop Timer (' : '▶ Start Timer (') + fmtDurationMins(d.tracked_minutes || Math.round(Number(d.logged_hours || 0) * 60)) + ')';
      tBtn.className = 'br-btn ' + (running ? 'br-btn-danger' : 'br-btn-primary');
    }

    var statusOpts = state.statuses.map(function (s) {
      return '<option value="' + esc(s.key) + '"' + (s.key === d.status ? ' selected' : '') + '>' + esc(s.label) + '</option>';
    }).join('');
    var edOpts = '<option value="">Unassigned</option>' + state.editors.map(function (e) {
      return '<option value="' + e.id + '"' + (Number(e.id) === Number(d.assigned_editor_id) ? ' selected' : '') + '>' + esc(e.full_name) + '</option>';
    }).join('');
    var wtOpts = state.workTypes.map(function (w) {
      return '<option value="' + esc(w.key) + '"' + (w.key === d.work_type_key ? ' selected' : '') + '>' + esc(w.label) + '</option>';
    }).join('');
    var stTypeOpts = state.subtaskTypes.map(function (st) {
      return '<option value="' + esc(st.key) + '">' + esc(st.label) + '</option>';
    }).join('');

    var linksHtml = links.map(function (lk) {
      return '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 8px;background:var(--bg-canvas);border-radius:6px;font-size:12.5px;">' +
        '<div><span class="br-badge">' + esc(lk.link_kind) + '</span> <strong>' + esc(lk.version_label || '') + '</strong> ' +
        '<a href="' + esc(lk.url) + '" target="_blank" rel="noopener noreferrer">' + esc(lk.url) + '</a></div>' +
        '<span style="font-size:11px;color:var(--text-secondary);">' + esc(lk.access_note || '') + '</span></div>';
    }).join('') || '<div style="font-size:12px;color:var(--text-secondary);">No links attached yet (links only, no file uploads).</div>';

    var tagsHtml = tags.map(function (t) {
      var nm = t.name || t;
      var tid = t.id || nm;
      return '<span class="br-badge accent">' + esc(nm) +
        (state.canEdit ? ' <button type="button" style="all:unset;cursor:pointer;font-weight:700;margin-left:4px;" aria-label="Remove tag" data-b3-del-tag="' + esc(tid) + '">×</button>' : '') +
        '</span>';
    }).join('') || '<span style="font-size:12px;color:var(--text-secondary);">No tags</span>';

    var subHtml = subtasks.map(function (s) {
      return '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 8px;background:var(--bg-canvas);border-radius:6px;font-size:12.5px;">' +
        '<label style="display:flex;align-items:center;gap:8px;cursor:pointer;min-width:0;flex:1;">' +
          '<input type="checkbox" data-b3-sub-toggle="' + Number(s.id) + '" ' + (s.status === 'done' ? 'checked' : '') + '>' +
          '<span>' + esc(s.title) + '</span>' +
          (s.subtask_type_key ? '<span class="br-badge">' + esc(s.subtask_type_key) + '</span>' : '') +
        '</label>' +
        '<span style="font-size:11.5px;color:var(--text-secondary);">' + esc(s.assignee_name || '') +
          (s.estimate_minutes ? ' · ' + s.estimate_minutes + 'm' : '') +
          (s.due_on ? ' · ' + esc(s.due_on) : '') +
        '</span>' +
      '</div>';
    }).join('') || '<div style="font-size:12px;color:var(--text-secondary);">No subtasks yet.</div>';

    var chkDone = checklists.filter(function (c) { return !!c.checked_at; }).length;
    var chkHtml = checklists.map(function (c) {
      return '<label style="display:flex;align-items:center;gap:8px;padding:5px 8px;background:var(--bg-canvas);border-radius:6px;font-size:12.5px;cursor:pointer;">' +
        '<input type="checkbox" data-b3-chk-toggle="' + Number(c.id) + '" ' + (c.checked_at ? 'checked' : '') + '>' +
        '<span class="br-badge">P' + esc(c.pass_no || 1) + '</span> <span>' + esc(c.label) + '</span></label>';
    }).join('') || '<div style="font-size:12px;color:var(--text-secondary);">No checklist items yet.</div>';

    var revHtml = revisions.map(function (r) {
      return '<div style="padding:6px 8px;background:var(--bg-canvas);border-radius:6px;font-size:12px;display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;">' +
        '<span><strong>Round ' + esc(r.round_number) + '</strong> · ' + esc(r.cause || r.requested_by_type || 'client') + (r.is_overage ? ' <span class="br-badge bad">OVERAGE</span>' : '') + '</span>' +
        '<span style="color:var(--text-secondary);">' + esc(r.notes || '') + '</span></div>';
    }).join('') || '<div style="font-size:12px;color:var(--text-secondary);">No client revision rounds recorded.</div>';

    var cfHtml = customFields.map(function (cf) {
      var val = cfVals[cf.field_key] != null ? cfVals[cf.field_key] : (cf.value != null ? cf.value : '');
      return '<div class="sz-field"><label>' + esc(cf.label) + '</label>' +
        '<input class="br-input b3-cf-inp" data-cf-key="' + esc(cf.field_key) + '" value="' + esc(val) + '"></div>';
    }).join('');

    el('b3-task-left').innerHTML =
      '<div class="sz-prop-bar" style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">' +
        '<span class="sz-status-chip" data-status="' + esc(d.status) + '">' + esc(statusLabel(d.status)) + '</span>' +
        '<select class="br-select" id="b3-tv-status" aria-label="Status" style="width:auto;">' + statusOpts + '</select>' +
        '<span style="font-size:12.5px;color:var(--text-secondary);">Client: <strong>' + esc(d.company_name || d.client_name || '') + '</strong> · Project: <strong>' + esc(d.project_title || '') + '</strong></span>' +
      '</div>' +
      '<form id="b3-tv-props-form" class="sz-b3-prop-grid">' +
        '<div class="sz-field" style="grid-column:1/-1;"><label for="b3-tv-title">Title</label><input class="br-input" id="b3-tv-title" name="title" value="' + esc(d.title || '') + '"></div>' +
        '<div class="sz-field"><label for="b3-tv-assignee">Assignee</label><select class="br-select" id="b3-tv-assignee" name="assigned_editor_id">' + edOpts + '</select></div>' +
        '<div class="sz-field"><label for="b3-tv-prio">Priority</label><select class="br-select" id="b3-tv-prio" name="priority">' +
          [1, 2, 3, 4].map(function (p) { return '<option value="' + p + '"' + (Number(d.priority || 3) === p ? ' selected' : '') + '>P' + p + '</option>'; }).join('') +
        '</select></div>' +
        '<div class="sz-field"><label for="b3-tv-wtype">Work Type</label><select class="br-select" id="b3-tv-wtype" name="work_type_key">' + wtOpts + '</select></div>' +
        '<div class="sz-field"><label for="b3-tv-due">Due (Asia/Dhaka)</label><input class="br-input" id="b3-tv-due" name="due_at" type="datetime-local" value="' + esc(dhakaLocalInput(d.due_at)) + '"></div>' +
        '<div class="sz-field"><label for="b3-tv-est">Estimate (hours)</label><input class="br-input" id="b3-tv-est" name="estimated_hours" type="number" step="0.25" value="' + esc(d.estimated_hours != null ? d.estimated_hours : 0) + '"></div>' +
        '<div class="sz-field" style="grid-column:1/-1;"><label for="b3-tv-brief">Description / Brief (Markdown)</label><textarea class="br-textarea" id="b3-tv-brief" name="brief_notes" rows="3">' + esc(d.brief_notes || '') + '</textarea></div>' +
        '<div style="grid-column:1/-1;display:flex;justify-content:flex-end;"><button type="submit" class="br-btn br-btn-primary">Save Details</button></div>' +
      '</form>' +
      '<div class="sz-b3-section"><h4>Tags</h4><div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px;">' + tagsHtml + '</div>' +
        '<form id="b3-tv-tag-form" style="display:flex;gap:6px;"><input class="br-input" name="tag" placeholder="Add tag..." style="max-width:220px;"><button type="submit" class="br-btn">Add Tag</button></form></div>' +
      '<div class="sz-b3-section"><h4>External Links (Links Only)</h4><div style="display:flex;flex-direction:column;gap:6px;margin-bottom:8px;">' + linksHtml + '</div>' +
        '<form id="b3-tv-link-form" style="display:flex;gap:6px;flex-wrap:wrap;">' +
          '<select class="br-select" name="link_kind" style="width:auto;"><option value="raw_footage">Raw Footage</option><option value="review_v">Review Cut</option><option value="working_project">Working Project</option><option value="final_delivery">Final Delivery</option></select>' +
          '<input class="br-input" name="version_label" value="v1" style="width:70px;" placeholder="v1">' +
          '<input class="br-input" name="url" type="url" required placeholder="https://..." style="flex:1 1 200px;">' +
          '<button type="submit" class="br-btn">Attach Link</button></form></div>' +
      (cfHtml ? '<div class="sz-b3-section"><h4>Custom Fields</h4><form id="b3-tv-cf-form" class="sz-b3-prop-grid">' + cfHtml + '<div style="grid-column:1/-1;display:flex;justify-content:flex-end;"><button type="submit" class="br-btn">Save Custom Fields</button></div></form></div>' : '') +
      '<div class="sz-b3-section"><h4>Subtasks (' + subtasks.filter(function (s) { return s.status === 'done'; }).length + '/' + subtasks.length + ')</h4>' +
        '<div style="display:flex;flex-direction:column;gap:6px;margin-bottom:8px;">' + subHtml + '</div>' +
        '<form id="b3-tv-sub-form" style="display:flex;gap:6px;flex-wrap:wrap;">' +
          '<input class="br-input" name="title" placeholder="New subtask title..." required style="flex:1 1 180px;">' +
          '<select class="br-select" name="subtask_type_key" style="width:auto;"><option value="">Type...</option>' + stTypeOpts + '</select>' +
          '<select class="br-select" name="assignee_employee_id" style="width:auto;">' + edOpts + '</select>' +
          '<input class="br-input" name="estimate_minutes" type="number" min="0" placeholder="Est min" style="width:88px;">' +
          '<button type="submit" class="br-btn br-btn-primary">Add Subtask</button></form></div>' +
      '<div class="sz-b3-section"><h4>Checklist (' + chkDone + '/' + checklists.length + ')</h4><div style="display:flex;flex-direction:column;gap:5px;">' + chkHtml + '</div></div>' +
      '<div class="sz-b3-section"><h4>Revision History</h4><div style="display:flex;flex-direction:column;gap:5px;">' + revHtml + '</div></div>';

    renderActivityStream();
  }

  function renderActivityStream() {
    var box = el('b3-task-stream');
    if (!box || !state.activeTaskDetail) return;
    var items = state.activeTaskDetail.activity || [];
    var flt = state.activityFilter;
    var filtered = items.filter(function (a) {
      var cat = String(a.category || '').toLowerCase();
      var kind = String(a.kind || a.type || 'history').toLowerCase();
      if (flt === 'comments') return cat === 'comment' || kind.indexOf('comment') > -1 || kind.indexOf('message') > -1;
      if (flt === 'history') return cat !== 'comment' && kind.indexOf('comment') < 0 && kind.indexOf('message') < 0;
      return true;
    });
    box.innerHTML = filtered.map(function (a) {
      var msg = (a.title ? a.title + (a.body ? ': ' : '') : '') + (a.body || a.summary || a.action || '');
      return '<div class="sz-b3-act-item">' +
        '<div class="sz-b3-act-meta"><strong>' + esc(a.actor_name || a.actor_email || 'System') + '</strong><span>' + esc(fmtDhakaDateTime(a.created_at)) + '</span></div>' +
        '<div>' + esc(msg) + '</div>' +
      '</div>';
    }).join('') || '<div class="sz-empty">No activity yet.</div>';
  }

  /* ------------------------------------------------ Quick Pickers & Shortcuts */
  function openQuickPicker(cardId, mode) {
    var modal = el('b3-quick-picker-modal');
    var body = el('b3-qp-body');
    var title = el('b3-qp-title');
    if (!modal || !body) return;
    var item = state.items.find(function (x) { return Number(x.id) === Number(cardId); });
    if (!item) return;
    state.quickPicker = { id: Number(cardId), mode: mode };
    if (mode === 'status') {
      title.textContent = 'Set Status — ' + item.task_code;
      body.innerHTML = '<div style="display:flex;flex-direction:column;gap:6px;">' + state.statuses.map(function (s) {
        return '<button type="button" class="br-btn" style="justify-content:flex-start;" data-qp-val="' + esc(s.key) + '">' +
          '<span class="sz-status-dot" data-status="' + esc(s.key) + '"></span> ' + esc(s.label) + '</button>';
      }).join('') + '</div>';
    } else if (mode === 'assignee') {
      title.textContent = 'Assign Editor — ' + item.task_code;
      body.innerHTML = '<div style="display:flex;flex-direction:column;gap:6px;">' +
        '<button type="button" class="br-btn" data-qp-val="">Unassigned</button>' +
        state.editors.map(function (e) {
          return '<button type="button" class="br-btn" style="justify-content:flex-start;" data-qp-val="' + e.id + '">' + esc(e.full_name) + '</button>';
        }).join('') + '</div>';
    } else if (mode === 'priority') {
      title.textContent = 'Set Priority — ' + item.task_code;
      body.innerHTML = '<div style="display:flex;gap:8px;flex-wrap:wrap;">' +
        [1, 2, 3, 4].map(function (p) {
          return '<button type="button" class="br-btn" data-qp-val="' + p + '">' + esc(PRIO_LABELS[p]) + '</button>';
        }).join('') + '</div>';
    } else if (mode === 'due') {
      title.textContent = 'Set Due Date — ' + item.task_code;
      body.innerHTML = '<form id="b3-qp-due-form" style="display:flex;gap:8px;">' +
        '<input class="br-input" type="datetime-local" name="due_at" value="' + esc(dhakaLocalInput(item.due_at)) + '" required>' +
        '<button type="submit" class="br-btn br-btn-primary">Save</button></form>';
    }
    modal.classList.add('open');
  }

  function toggleTimerForCard(delivId) {
    var item = state.items.find(function (x) { return Number(x.id) === Number(delivId); });
    var running = item && item.running_timer_mine;
    var url = running ? '/work/api/timer/stop' : '/work/api/timer/start';
    var body = running ? {} : { deliverable_id: Number(delivId) };
    window.szFetch(url, { method: 'POST', body: JSON.stringify(body) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok) return toast((res.j && res.j.error) || 'Timer action failed', 'error');
        toast(running ? 'Timer stopped' : 'Timer started');
        fetchBoard(true);
        if (Number(state.activeTaskId) === Number(delivId)) openTaskView(delivId);
      });
  }

  function patchDeliverableFields(delivId, fields, updatedAt) {
    var payload = Object.assign({}, fields);
    if (updatedAt) payload.updated_at = updatedAt;
    return window.szFetch('/production/api/v3/deliverables/' + encodeURIComponent(delivId), {
      method: 'PATCH',
      body: JSON.stringify(payload)
    }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, status: r.status, j: j }; }); });
  }

  /* ------------------------------------------------ Event Bindings */
  function initEvents() {
    // View tabs
    document.addEventListener('click', function (ev) {
      var vtab = ev.target.closest('.sz-b3-vtab');
      if (vtab) {
        state.activeView = vtab.dataset.b3View;
        renderActiveView();
        return;
      }

      var mcol = ev.target.closest('[data-b3-mcol]');
      if (mcol) {
        state.mobileCol = mcol.dataset.b3Mcol;
        renderBoardView();
        return;
      }

      var tcol = ev.target.closest('[data-b3-toggle-col]');
      if (tcol) {
        var colK = tcol.dataset.b3ToggleCol;
        state.collapsedCols[colK] = !state.collapsedCols[colK];
        renderBoardView();
        return;
      }

      var timerBtn = ev.target.closest('[data-b3-timer]');
      if (timerBtn) {
        ev.stopPropagation();
        toggleTimerForCard(Number(timerBtn.dataset.b3Timer));
        return;
      }

      var openBtn = ev.target.closest('[data-b3-open]');
      if (openBtn) {
        ev.stopPropagation();
        openTaskView(Number(openBtn.dataset.b3Open));
        return;
      }

      var card = ev.target.closest('.sz-b3-card');
      if (card) {
        var id = Number(card.dataset.delivId);
        if (ev.shiftKey) {
          ev.preventDefault();
          if (state.selectedIds.has(id)) state.selectedIds.delete(id);
          else state.selectedIds.add(id);
          state.lastSelectedId = id;
          renderBoardView();
          updateBulkBar();
          return;
        }
      }

      var qOpen = ev.target.closest('[data-b3-quick-open]');
      if (qOpen) {
        var stKey = qOpen.dataset.b3QuickOpen;
        var slot = qOpen.closest('[data-quick-slot]');
        if (slot) {
          var clOpts = state.clients.map(function (c) {
            return '<option value="' + c.id + '">' + esc(c.company_name) + '</option>';
          }).join('');
          slot.innerHTML = '<form class="sz-b3-quick-form" data-b3-quick-form="' + esc(stKey) + '">' +
            '<input class="br-input" name="title" placeholder="Task title..." required autofocus>' +
            '<select class="br-select" name="client_id" required>' + clOpts + '</select>' +
            '<div style="display:flex;gap:6px;justify-content:flex-end;">' +
              '<button type="button" class="br-btn" data-b3-quick-cancel="' + esc(stKey) + '">Cancel</button>' +
              '<button type="submit" class="br-btn br-btn-primary">Add</button>' +
            '</div></form>';
          var inp = slot.querySelector('input[name="title"]');
          if (inp) inp.focus();
        }
        return;
      }

      var qCancel = ev.target.closest('[data-b3-quick-cancel]');
      if (qCancel) {
        renderBoardView();
        return;
      }

      var delTag = ev.target.closest('[data-b3-del-tag]');
      if (delTag && state.activeTaskId) {
        window.szFetch('/production/api/v3/deliverables/' + encodeURIComponent(state.activeTaskId) + '/tags/' + encodeURIComponent(delTag.dataset.b3DelTag), {
          method: 'DELETE',
          body: '{}'
        }).then(function () { openTaskView(state.activeTaskId); fetchBoard(true); });
        return;
      }

      var qpBtn = ev.target.closest('[data-qp-val]');
      if (qpBtn && state.quickPicker) {
        var qp = state.quickPicker;
        var val = qpBtn.dataset.qpVal;
        el('b3-quick-picker-modal').classList.remove('open');
        if (qp.mode === 'status') {
          attemptTransition(qp.id, val);
        } else {
          var item = state.items.find(function (x) { return Number(x.id) === Number(qp.id); });
          var patch = {};
          if (qp.mode === 'assignee') patch.assigned_editor_id = val ? Number(val) : null;
          if (qp.mode === 'priority') patch.priority = Number(val);
          patchDeliverableFields(qp.id, patch, item && item.updated_at).then(function (res) {
            if (!res.ok) toast((res.j && res.j.error) || 'Update failed', 'error');
            else { toast('Updated'); fetchBoard(true); }
          });
        }
        return;
      }

      var actTab = ev.target.closest('[data-b3-act-filter]');
      if (actTab) {
        state.activityFilter = actTab.dataset.b3ActFilter;
        document.querySelectorAll('[data-b3-act-filter]').forEach(function (b) {
          b.classList.toggle('active', b === actTab);
        });
        renderActivityStream();
      }
    });

    // Change events
    document.addEventListener('change', function (ev) {
      var t = ev.target;
      if (t.id === 'b3-groupby') { state.groupBy = t.value; renderActiveView(); return; }
      if (t.id === 'b3-swimlanes') { state.swimlanes = t.checked; renderBoardView(); return; }
      if (t.id === 'b3-flt-assignee') { state.filters.assignee = t.value; renderActiveView(); return; }
      if (t.id === 'b3-flt-client') { state.filters.client = t.value; renderActiveView(); return; }
      if (t.id === 'b3-flt-worktype') { state.filters.workType = t.value; renderActiveView(); return; }
      if (t.id === 'b3-flt-prio') { state.filters.priority = t.value; renderActiveView(); return; }
      if (t.id === 'b3-flt-due') { state.filters.due = t.value; renderActiveView(); return; }
      if (t.id === 'b3-flt-tag') { state.filters.tag = t.value; renderActiveView(); return; }
      if (t.id === 'b3-flt-overdue-sub') { state.filters.overdueSubtasks = t.checked; renderActiveView(); return; }
      if (t.id === 'b3-tv-status' && state.activeTaskId) {
        attemptTransition(state.activeTaskId, t.value);
        return;
      }
      if (t.dataset.b3TableStatus) {
        attemptTransition(Number(t.dataset.b3TableStatus), t.value);
        return;
      }
      if (t.dataset.b3TablePrio) {
        var item = state.items.find(function (x) { return Number(x.id) === Number(t.dataset.b3TablePrio); });
        patchDeliverableFields(Number(t.dataset.b3TablePrio), { priority: Number(t.value) }, item && item.updated_at)
          .then(function (res) { if (res.ok) fetchBoard(true); else toast((res.j && res.j.error) || 'Failed', 'error'); });
        return;
      }
      if (t.dataset.b3SubToggle) {
        window.szFetch('/work/api/subtasks/' + encodeURIComponent(t.dataset.b3SubToggle), {
          method: 'PATCH', body: JSON.stringify({ status: t.checked ? 'done' : 'todo' })
        }).then(function () { if (state.activeTaskId) openTaskView(state.activeTaskId); fetchBoard(true); });
        return;
      }
      if (t.dataset.b3ChkToggle && state.activeTaskId) {
        window.szFetch('/work/api/checklists/' + encodeURIComponent(state.activeTaskId) + '/items/' + encodeURIComponent(t.dataset.b3ChkToggle) + '/toggle', {
          method: 'POST', body: JSON.stringify({ is_checked: t.checked })
        }).then(function () { openTaskView(state.activeTaskId); fetchBoard(true); });
      }
    });

    // Search input
    var qInp = el('b3-flt-q');
    if (qInp) {
      qInp.addEventListener('input', function () {
        state.filters.q = qInp.value.trim();
        renderActiveView();
      });
    }

    // Me filter pill
    var meBtn = el('b3-flt-me');
    if (meBtn) {
      meBtn.addEventListener('click', function () {
        state.filters.me = !state.filters.me;
        meBtn.classList.toggle('active', state.filters.me);
        renderActiveView();
      });
    }

    // Forms (quick add, task view forms, transition prompt, due quick picker, comment)
    document.addEventListener('submit', function (ev) {
      var f = ev.target;
      if (f.dataset.b3QuickForm) {
        ev.preventDefault();
        var statusKey = f.dataset.b3QuickForm;
        window.szFetch('/production/api/v3/quick-add', {
          method: 'POST',
          body: JSON.stringify({
            title: f.title.value.trim(),
            client_id: Number(f.client_id.value),
            status: statusKey
          })
        }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast((res.j && res.j.error) || 'Quick add failed', 'error');
            toast('Task added');
            fetchBoard(true);
          });
        return;
      }

      if (f.id === 'b3-trans-form' && state.pendingTransition) {
        ev.preventDefault();
        var pt = state.pendingTransition;
        var extra = {};
        new FormData(f).forEach(function (v, k) {
          if (k === 'fault_main' || k === 'fault_subtask_id') return;
          if (String(v).trim() !== '') extra[k] = String(v).trim();
        });
        var causeInp = f.querySelector('#b3-tr-cause');
        if (causeInp) {
          var faultMainInp = f.querySelector('input[name="fault_main"]');
          var subIds = [];
          f.querySelectorAll('input[name="fault_subtask_id"]:checked').forEach(function (cb) {
            subIds.push(Number(cb.value));
          });
          extra.fault_scope = {
            main: faultMainInp ? !!faultMainInp.checked : true,
            subtask_ids: subIds
          };
        }
        el('b3-transition-modal').classList.remove('open');
        state.pendingTransition = null;
        attemptTransition(pt.delivId, pt.toStatus, extra);
        return;
      }

      if (f.id === 'b3-tv-props-form' && state.activeTaskId) {
        ev.preventDefault();
        var d = (state.activeTaskDetail && (state.activeTaskDetail.deliverable || state.activeTaskDetail)) || {};
        var body = {
          title: f.title.value.trim(),
          assigned_editor_id: f.assigned_editor_id.value ? Number(f.assigned_editor_id.value) : null,
          priority: Number(f.priority.value),
          work_type_key: f.work_type_key.value,
          estimated_hours: Number(f.estimated_hours.value || 0),
          brief_notes: f.brief_notes.value
        };
        if (f.due_at.value) body.due_at = f.due_at.value + '+06:00';
        var startedStatuses = ['in_progress', 'in_review', 'in_revision', 'delivered', 'client_feedback', 'completed'];
        if (d.work_type_key && body.work_type_key !== d.work_type_key && startedStatuses.indexOf(d.status) > -1) {
          var wtReason = window.prompt('Changing work type after work started requires a reason (5+ chars):');
          if (!wtReason || wtReason.trim().length < 5) return;
          body.reason = wtReason.trim();
        }
        patchDeliverableFields(state.activeTaskId, body, d.updated_at).then(function (res) {
          if (!res.ok) return toast((res.j && res.j.error) || 'Could not save', 'error');
          toast('Deliverable saved');
          openTaskView(state.activeTaskId);
          fetchBoard(true);
        });
        return;
      }

      if (f.id === 'b3-tv-tag-form' && state.activeTaskId) {
        ev.preventDefault();
        var tg = (f.tag.value || '').trim();
        if (!tg) return;
        window.szFetch('/production/api/v3/deliverables/' + encodeURIComponent(state.activeTaskId) + '/tags', {
          method: 'POST', body: JSON.stringify({ name: tg })
        }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast((res.j && res.j.error) || 'Tag failed', 'error');
            openTaskView(state.activeTaskId);
            fetchBoard(true);
          });
        return;
      }

      if (f.id === 'b3-tv-link-form' && state.activeTaskId) {
        ev.preventDefault();
        var lbody = {};
        new FormData(f).forEach(function (v, k) { lbody[k] = v; });
        window.szFetch('/production/api/deliverables/' + encodeURIComponent(state.activeTaskId) + '/links', {
          method: 'POST', body: JSON.stringify(lbody)
        }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast((res.j && res.j.error) || 'Invalid link', 'error');
            toast('Link saved');
            openTaskView(state.activeTaskId);
          });
        return;
      }

      if (f.id === 'b3-tv-cf-form' && state.activeTaskId) {
        ev.preventDefault();
        var vals = {};
        f.querySelectorAll('.b3-cf-inp').forEach(function (inp) { vals[inp.dataset.cfKey] = inp.value; });
        window.szFetch('/settings/api/custom-fields/deliverable/' + encodeURIComponent(state.activeTaskId), {
          method: 'POST', body: JSON.stringify({ values: vals })
        }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast((res.j && res.j.error) || 'Custom field save failed', 'error');
            toast('Custom fields saved');
          });
        return;
      }

      if (f.id === 'b3-tv-sub-form' && state.activeTaskId) {
        ev.preventDefault();
        var sbody = {
          deliverable_id: state.activeTaskId,
          title: f.title.value.trim(),
          subtask_type_key: f.subtask_type_key.value || null,
          assignee_employee_id: f.assignee_employee_id.value ? Number(f.assignee_employee_id.value) : null,
          estimate_minutes: f.estimate_minutes.value ? Number(f.estimate_minutes.value) : null
        };
        window.szFetch('/work/api/subtasks', { method: 'POST', body: JSON.stringify(sbody) })
          .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast((res.j && res.j.error) || 'Subtask failed', 'error');
            openTaskView(state.activeTaskId);
            fetchBoard(true);
          });
        return;
      }

      if (f.id === 'b3-comment-form' && state.activeTaskId) {
        ev.preventDefault();
        var txt = (f.body.value || '').trim();
        if (!txt) return;
        window.szFetch('/api/chatter/deliverable/' + encodeURIComponent(state.activeTaskId) + '/message', {
          method: 'POST', body: JSON.stringify({ body: txt })
        }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast((res.j && res.j.error) || 'Comment failed', 'error');
            f.body.value = '';
            openTaskView(state.activeTaskId);
          });
        return;
      }

      if (f.id === 'b3-qp-due-form' && state.quickPicker) {
        ev.preventDefault();
        var qpId = state.quickPicker.id;
        var item = state.items.find(function (x) { return Number(x.id) === Number(qpId); });
        el('b3-quick-picker-modal').classList.remove('open');
        patchDeliverableFields(qpId, { due_at: f.due_at.value + '+06:00' }, item && item.updated_at).then(function (res) {
          if (!res.ok) toast((res.j && res.j.error) || 'Failed', 'error');
          else { toast('Due date updated'); fetchBoard(true); }
        });
      }
    });

    // Bulk bar actions
    var bulkApply = el('sz-b3-bulk-apply');
    if (bulkApply) {
      bulkApply.addEventListener('click', function () {
        var ids = Array.from(state.selectedIds);
        if (!ids.length) return;
        var action = el('sz-b3-bulk-action').value;
        var val = el('sz-b3-bulk-val').value.trim();
        if (!action || !val) return toast('Select bulk action and value', 'warn');
        if (action === 'status') {
          ids.forEach(function (id) { attemptTransition(id, val); });
          state.selectedIds.clear();
          updateBulkBar();
          return;
        }
        window.szFetch('/work/api/bulk', {
          method: 'POST',
          body: JSON.stringify({ action: action, kind: 'deliverable', ids: ids, value: val })
        }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast((res.j && res.j.error) || 'Bulk update failed', 'error');
            toast('Updated ' + (res.j.updated || ids.length) + ' item(s)');
            state.selectedIds.clear();
            fetchBoard(true);
          });
      });
    }
    var bulkClear = el('sz-b3-bulk-clear');
    if (bulkClear) {
      bulkClear.addEventListener('click', function () {
        state.selectedIds.clear();
        renderBoardView();
        updateBulkBar();
      });
    }

    // Task view timer button
    var tvTimer = el('b3-task-timer-btn');
    if (tvTimer) {
      tvTimer.addEventListener('click', function () {
        if (state.activeTaskId) toggleTimerForCard(state.activeTaskId);
      });
    }

    // Cascade apply for v3 gantt
    var casBtn = el('cascade-apply-btn');
    if (casBtn) {
      casBtn.addEventListener('click', function () {
        if (!window.pendingV3Cascade) return;
        window.szFetch('/work/api/dependencies/apply-cascade', {
          method: 'POST', body: JSON.stringify(window.pendingV3Cascade)
        }).then(function (r) { return r.json(); }).then(function (res) {
          if (res.ok) {
            el('cascade-modal').classList.remove('open');
            toast('Schedule cascade applied');
            fetchBoard(true);
          } else {
            toast(res.error || 'Error', 'error');
          }
        });
      });
    }

    // Keyboard shortcuts on focused card: S, A, P, D, T, Enter
    document.addEventListener('keydown', function (ev) {
      var tag = (ev.target && ev.target.tagName) ? ev.target.tagName.toUpperCase() : '';
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      var card = document.activeElement && document.activeElement.classList && document.activeElement.classList.contains('sz-b3-card')
        ? document.activeElement : null;
      if (!card) return;
      var id = Number(card.dataset.delivId);
      var k = (ev.key || '').toLowerCase();
      if (k === 'enter') { ev.preventDefault(); openTaskView(id); }
      else if (k === 's') { ev.preventDefault(); openQuickPicker(id, 'status'); }
      else if (k === 'a') { ev.preventDefault(); openQuickPicker(id, 'assignee'); }
      else if (k === 'p') { ev.preventDefault(); openQuickPicker(id, 'priority'); }
      else if (k === 'd') { ev.preventDefault(); openQuickPicker(id, 'due'); }
      else if (k === 't') { ev.preventDefault(); toggleTimerForCard(id); }
    });

    // Save View button
    var svBtn = el('b3-save-view-btn');
    if (svBtn) {
      svBtn.addEventListener('click', function () {
        var name = window.prompt('Save current production view as:');
        if (!name) return;
        var vt = ['board', 'list', 'table', 'gantt', 'calendar'].indexOf(state.activeView) > -1 ? state.activeView : 'board';
        window.szFetch('/work/api/saved-views', {
          method: 'POST',
          body: JSON.stringify({
            name: name,
            view_type: vt,
            visibility: 'private',
            config_json: { groupBy: state.groupBy, filters: state.filters }
          })
        }).then(function (r) { return r.json(); }).then(function (d) {
          if (d.ok) { toast('Saved view created'); fetchBoard(true); }
          else toast(d.error || 'Error', 'error');
        });
      });
    }

    // New deliverable modal form (keep parity with v2 modal)
    var df = el('deliv-form');
    if (df) {
      df.addEventListener('submit', function (e) {
        e.preventDefault();
        var body = {};
        new FormData(df).forEach(function (v, k) { if (v !== '') body[k] = v; });
        window.szFetch('/production/api/deliverables', { method: 'POST', body: JSON.stringify(body) })
          .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok) return toast(res.j.error || 'Failed', 'error');
            el('deliv-modal').classList.remove('open');
            df.reset();
            toast('Deliverable created');
            fetchBoard(true);
          });
      });
    }

    // Close task modal removes activeTaskId
    document.querySelectorAll('[data-modal-close="b3-task-modal"]').forEach(function (b) {
      b.addEventListener('click', function () { state.activeTaskId = null; });
    });

    // 30s live refresh + focus refresh (skip when modal open or typing)
    function maybeRefresh() {
      if (document.hidden) return;
      if (document.querySelector('.sz-modal-backdrop.open')) return;
      var ae = document.activeElement;
      if (ae && ['INPUT', 'TEXTAREA', 'SELECT'].indexOf((ae.tagName || '').toUpperCase()) > -1) return;
      fetchBoard(true);
    }
    state.refreshTimer = setInterval(maybeRefresh, 30000);
    window.addEventListener('focus', maybeRefresh);
  }

  function boot() {
    if (!el('sz-b3-root')) return;
    loadBoot();
    populateFilterOptions();
    initEvents();
    renderActiveView();
    fetchBoard(true);
    window.openDelivDrawer = openTaskView;
    window.szBoardV3OpenTask = openTaskView;
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
}());
