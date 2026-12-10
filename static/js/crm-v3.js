/* StoryZenic Digital ERP v3 Phase 5 — CRM v3, Outreach, AI Queue & Overview UI
 * Zero inline event handlers (CSP script-src-attr 'none'). Uses window.szFetch, window.szEsc, window.szToast.
 */
(function () {
  'use strict';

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

  function csrfToken() {
    var m = document.querySelector('meta[name="csrf-token"]');
    return m ? m.getAttribute('content') : '';
  }

  function apiFetch(url, opts) {
    if (window.szFetch) return window.szFetch(url, opts);
    opts = opts || {};
    var headers = Object.assign({}, opts.headers || {});
    if (opts.method && opts.method.toUpperCase() !== 'GET') {
      headers['X-CSRF-Token'] = csrfToken();
      if (opts.body && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
    }
    return fetch(url, Object.assign({ credentials: 'same-origin' }, opts, { headers: headers }));
  }

  function jsonResp(promise) {
    return promise.then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        return { ok: r.ok, status: r.status, data: data };
      });
    });
  }

  function readBootstrap(id) {
    var node = el(id);
    if (!node) return null;
    try { return JSON.parse(node.textContent || '{}'); } catch (e) { return null; }
  }

  function safeUrl(u) {
    var s = String(u || '').trim();
    if (!s) return '';
    if (s.charAt(0) === '/' && s.charAt(1) !== '/') return s;
    if (/^https?:\/\//i.test(s)) return s;
    return '';
  }

  function fmtMoney(cur, amt) {
    var n = Number(amt || 0);
    return esc(cur || 'USD') + ' ' + n.toLocaleString('en-US', { maximumFractionDigits: 0 });
  }

  function fmtDateShort(iso) {
    if (!iso) return '';
    return String(iso).slice(0, 16).replace('T', ' ');
  }

  function copyToClipboard(text, label) {
    if (!text) {
      toast('No ' + (label || 'link') + ' configured yet.', 'warn');
      return;
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        toast((label || 'Link') + ' copied to clipboard.');
      }).catch(function () {
        toast('Booking link: ' + text);
      });
    } else {
      toast('Booking link: ' + text);
    }
  }

  /* ========================================================================
   * Shared Quick Action Modals (Log Call, Draft Email, Create Proposal, Add Task)
   * ======================================================================== */
  function openQuickModal(opts) {
    var backdrop = el('c3-quick-action-modal');
    if (!backdrop) return;
    var titleEl = el('c3-qa-modal-title');
    var bodyEl = el('c3-qa-modal-body');
    var errEl = el('c3-qa-modal-err');
    if (titleEl) titleEl.textContent = opts.title || 'Action';
    if (errEl) errEl.textContent = '';
    if (bodyEl) bodyEl.innerHTML = opts.html || '';
    backdrop.hidden = false;
    var form = bodyEl ? bodyEl.querySelector('form') : null;
    if (form && opts.onSubmit) {
      form.addEventListener('submit', function (ev) {
        ev.preventDefault();
        if (errEl) errEl.textContent = '';
        opts.onSubmit(form, function (errMsg) {
          if (errEl) errEl.textContent = errMsg || 'Action failed.';
        }, function () {
          backdrop.hidden = true;
        });
      });
    }
    var cancelBtn = bodyEl ? bodyEl.querySelector('.c3-qa-cancel') : null;
    if (cancelBtn) {
      cancelBtn.addEventListener('click', function () { backdrop.hidden = true; });
    }
  }

  function openLogCallModal(kind, recordId, onDone) {
    openQuickModal({
      title: 'Log Call',
      html:
        '<form class="sz-c3-qa-form" style="display:flex;flex-direction:column;gap:10px;">' +
          '<div class="sz-c3-inline-field"><label for="c3-call-summary">Call Summary *</label>' +
            '<input id="c3-call-summary" name="summary" class="br-input" required placeholder="Discovery call with creator"></div>' +
          '<div class="sz-c3-inline-field"><label for="c3-call-notes">Notes / Outcome</label>' +
            '<textarea id="c3-call-notes" name="notes" rows="3" class="br-input" placeholder="Discussed monthly volume, pricing, and turnaround"></textarea></div>' +
          (kind === 'deal' ? (
            '<div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">' +
              '<div class="sz-c3-inline-field"><label for="c3-call-next">Next Action</label>' +
                '<input id="c3-call-next" name="next_action" class="br-input" placeholder="Send proposal deck"></div>' +
              '<div class="sz-c3-inline-field"><label for="c3-call-due">Next Action Due</label>' +
                '<input id="c3-call-due" name="next_action_due" type="date" class="br-input"></div>' +
            '</div>'
          ) : '') +
          '<div style="display:flex;justify-content:flex-end;gap:8px;">' +
            '<button type="button" class="br-btn c3-qa-cancel">Cancel</button>' +
            '<button type="submit" class="br-btn br-btn-primary">Save Call</button>' +
          '</div>' +
        '</form>',
      onSubmit: function (form, setErr, close) {
        var fd = new FormData(form);
        var payload = {};
        fd.forEach(function (v, k) { if (String(v).trim() !== '') payload[k] = String(v).trim(); });
        jsonResp(apiFetch('/crm/api/v3/records/' + encodeURIComponent(kind) + '/' + encodeURIComponent(recordId) + '/log-call', {
          method: 'POST',
          body: JSON.stringify(payload)
        })).then(function (res) {
          if (!res.ok) return setErr(res.data.error || 'Could not log call.');
          close();
          toast('Call logged.');
          if (onDone) onDone();
        });
      }
    });
  }

  function openDraftEmailModal(opts) {
    var leadId = opts.leadId || '';
    var personId = opts.personId || '';
    var defaultSubject = opts.subject || '';
    var hasLead = Boolean(leadId);
    openQuickModal({
      title: 'Draft Email (Approve-First)',
      html:
        '<form style="display:flex;flex-direction:column;gap:10px;">' +
          (hasLead ? (
            '<div class="sz-c3-inline-field"><label for="c3-draft-mode">Draft Method</label>' +
              '<select id="c3-draft-mode" name="mode" class="br-input">' +
                '<option value="ai">Queue AI Proposal Draft (Approve-First)</option>' +
                '<option value="manual">Create Manual Outreach Draft</option>' +
              '</select></div>'
          ) : '') +
          '<div class="sz-c3-inline-field"><label for="c3-draft-subj">Subject</label>' +
            '<input id="c3-draft-subj" name="subject" class="br-input" value="' + esc(defaultSubject) + '" placeholder="Post-production partnership with StoryZenic"></div>' +
          '<div class="sz-c3-inline-field"><label for="c3-draft-body">Body (used for manual draft)</label>' +
            '<textarea id="c3-draft-body" name="body_text" rows="4" class="br-input" placeholder="Hi there, sharing our recent editing work..."></textarea></div>' +
          '<div style="display:flex;justify-content:flex-end;gap:8px;">' +
            '<button type="button" class="br-btn c3-qa-cancel">Cancel</button>' +
            '<button type="submit" class="br-btn br-btn-primary">Create Draft</button>' +
          '</div>' +
        '</form>',
      onSubmit: function (form, setErr, close) {
        var fd = new FormData(form);
        var mode = hasLead ? (fd.get('mode') || 'ai') : 'manual';
        if (mode === 'ai' && hasLead) {
          jsonResp(apiFetch('/ai/api/jobs', {
            method: 'POST',
            body: JSON.stringify({
              job_type: 'outreach_draft',
              entity_kind: 'lead',
              entity_id: Number(leadId),
              process_now: true
            })
          })).then(function (res) {
            if (!res.ok) return setErr(res.data.error || 'Could not queue AI draft.');
            close();
            toast('AI email draft queued in AI Queue.');
          });
          return;
        }
        var subj = String(fd.get('subject') || '').trim();
        var body = String(fd.get('body_text') || '').trim();
        if (!subj || !body) return setErr('Subject and body are required for manual draft.');
        var payload = { subject: subj, body_text: body };
        if (leadId) payload.lead_id = Number(leadId);
        if (personId) payload.person_id = Number(personId);
        jsonResp(apiFetch('/outreach/api/drafts', {
          method: 'POST',
          body: JSON.stringify(payload)
        })).then(function (res) {
          if (!res.ok) return setErr(res.data.error || 'Could not save draft.');
          close();
          toast('Email draft saved to review queue.');
        });
      }
    });
  }

  function openCreateProposalModal(deals, defaultLeadId, onDone) {
    var list = deals || [];
    if (!list.length && !defaultLeadId) {
      toast('Link a deal before creating a proposal.', 'warn');
      return;
    }
    var optsHtml = list.map(function (d) {
      return '<option value="' + esc(d.id) + '"' + (String(d.id) === String(defaultLeadId) ? ' selected' : '') + '>' +
        esc(d.lead_name || ('Deal #' + d.id)) + '</option>';
    }).join('');
    openQuickModal({
      title: 'Create Proposal',
      html:
        '<form style="display:flex;flex-direction:column;gap:10px;">' +
          (list.length ? (
            '<div class="sz-c3-inline-field"><label for="c3-prop-lead">Deal *</label>' +
              '<select id="c3-prop-lead" name="lead_id" class="br-input">' + optsHtml + '</select></div>'
          ) : '<input type="hidden" name="lead_id" value="' + esc(defaultLeadId) + '">') +
          '<div class="sz-c3-inline-field"><label for="c3-prop-title">Proposal Title *</label>' +
            '<input id="c3-prop-title" name="title" class="br-input" required placeholder="Monthly YouTube Retainer Proposal"></div>' +
          '<div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;">' +
            '<div class="sz-c3-inline-field"><label for="c3-prop-amt">Total Amount *</label>' +
              '<input id="c3-prop-amt" name="total_amount" type="number" min="0" step="0.01" class="br-input" value="2500" required></div>' +
            '<div class="sz-c3-inline-field"><label for="c3-prop-cur">Currency</label>' +
              '<select id="c3-prop-cur" name="currency" class="br-input"><option value="USD">USD</option><option value="BDT">BDT</option><option value="EUR">EUR</option><option value="GBP">GBP</option></select></div>' +
            '<div class="sz-c3-inline-field"><label for="c3-prop-type">Billing</label>' +
              '<select id="c3-prop-type" name="billing_type" class="br-input"><option value="retainer">Retainer</option><option value="package">Package</option></select></div>' +
          '</div>' +
          '<div style="display:flex;justify-content:flex-end;gap:8px;">' +
            '<button type="button" class="br-btn c3-qa-cancel">Cancel</button>' +
            '<button type="submit" class="br-btn br-btn-primary">Create Proposal</button>' +
          '</div>' +
        '</form>',
      onSubmit: function (form, setErr, close) {
        var fd = new FormData(form);
        jsonResp(apiFetch('/crm/api/proposals', {
          method: 'POST',
          body: JSON.stringify({
            lead_id: Number(fd.get('lead_id')),
            title: String(fd.get('title') || '').trim(),
            total_amount: Number(fd.get('total_amount') || 0),
            currency: fd.get('currency') || 'USD',
            billing_type: fd.get('billing_type') || 'retainer'
          })
        })).then(function (res) {
          if (!res.ok) return setErr(res.data.error || 'Could not create proposal.');
          close();
          toast('Proposal created.');
          if (onDone) onDone();
        });
      }
    });
  }

  function openAddTaskModal(defaultContext, onDone) {
    openQuickModal({
      title: 'Add Task',
      html:
        '<form style="display:flex;flex-direction:column;gap:10px;">' +
          '<div class="sz-c3-inline-field"><label for="c3-task-title">Task Title *</label>' +
            '<input id="c3-task-title" name="title" class="br-input" required minlength="2" placeholder="Follow up on retainer scope"></div>' +
          '<div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">' +
            '<div class="sz-c3-inline-field"><label for="c3-task-due">Due Date</label>' +
              '<input id="c3-task-due" name="due_on" type="date" class="br-input"></div>' +
            '<div class="sz-c3-inline-field"><label for="c3-task-prio">Priority</label>' +
              '<select id="c3-task-prio" name="priority" class="br-input">' +
                '<option value="2">High (P2)</option><option value="3" selected>Normal (P3)</option><option value="1">Urgent (P1)</option><option value="4">Low (P4)</option>' +
              '</select></div>' +
          '</div>' +
          '<div class="sz-c3-inline-field"><label for="c3-task-desc">Notes</label>' +
            '<textarea id="c3-task-desc" name="description_md" rows="2" class="br-input">' + esc(defaultContext || '') + '</textarea></div>' +
          '<div style="display:flex;justify-content:flex-end;gap:8px;">' +
            '<button type="button" class="br-btn c3-qa-cancel">Cancel</button>' +
            '<button type="submit" class="br-btn br-btn-primary">Create Task</button>' +
          '</div>' +
        '</form>',
      onSubmit: function (form, setErr, close) {
        var fd = new FormData(form);
        var payload = {
          title: String(fd.get('title') || '').trim(),
          priority: Number(fd.get('priority') || 3),
          description_md: String(fd.get('description_md') || '').trim()
        };
        if (fd.get('due_on')) payload.due_on = fd.get('due_on');
        jsonResp(apiFetch('/work/api/tasks', {
          method: 'POST',
          body: JSON.stringify(payload)
        })).then(function (res) {
          if (!res.ok) return setErr(res.data.error || 'Could not create task.');
          close();
          toast('Task created.');
          if (onDone) onDone();
        });
      }
    });
  }

  /* ========================================================================
   * 1. Deals Board + Table + Required-Fields Modal + 3-Column Deal Drawer
   * ======================================================================== */
  function initDealsBoard() {
    var root = el('sz-c3-deals-root');
    if (!root) return;
    var boot = readBootstrap('c3-deals-bootstrap') || {};
    var state = {
      stages: boot.stages || [],
      deals: boot.deals || [],
      orgs: boot.organizations || [],
      users: boot.users || [],
      canEdit: Boolean(boot.can_edit),
      canCreate: Boolean(boot.can_create),
      view: 'board',
      mobileStage: (boot.stages && boot.stages[0]) ? boot.stages[0].stage_key : 'new',
      q: '',
      ownerId: '',
      activeDealId: null,
      activeDealData: null
    };

    var boardEl = el('c3-deals-board');
    var tableWrapEl = el('c3-deals-table-wrap');
    var tableBodyEl = el('c3-deals-table-body');
    var mobileNavEl = el('c3-mobile-col-nav');
    var viewBoardBtn = el('c3-view-board');
    var viewTableBtn = el('c3-view-table');
    var searchIn = el('c3-deal-search');
    var ownerSel = el('c3-deal-owner-filter');

    function stageByKey(k) {
      return state.stages.filter(function (s) { return s.stage_key === k; })[0] || null;
    }

    function dealById(id) {
      return state.deals.filter(function (d) { return Number(d.id) === Number(id); })[0] || null;
    }

    function filteredDeals() {
      return state.deals.filter(function (d) {
        if (state.ownerId && String(d.owner_id || '') !== String(state.ownerId)) return false;
        if (state.q) {
          var hay = ((d.lead_name || '') + ' ' + (d.organization_name || '') + ' ' + (d.brand_name || '') + ' ' + (d.owner_name || '')).toLowerCase();
          if (hay.indexOf(state.q) < 0) return false;
        }
        return true;
      });
    }

    function renderMobileColNav() {
      if (!mobileNavEl) return;
      mobileNavEl.innerHTML = state.stages.map(function (st) {
        var active = st.stage_key === state.mobileStage;
        var cnt = filteredDeals().filter(function (d) { return d.stage === st.stage_key; }).length;
        return '<button type="button" class="br-btn ' + (active ? 'br-btn-primary' : '') + '" data-c3-mstage="' + esc(st.stage_key) + '">' +
          esc(st.label) + ' (' + cnt + ')</button>';
      }).join('');
    }

    function renderBoard() {
      if (!boardEl) return;
      renderMobileColNav();
      var list = filteredDeals();
      boardEl.innerHTML = state.stages.map(function (st) {
        var colDeals = list.filter(function (d) { return d.stage === st.stage_key; });
        var weighted = colDeals.reduce(function (acc, d) { return acc + Number(d.weighted_value || 0); }, 0);
        var hideMobile = st.stage_key !== state.mobileStage ? ' sz-c3-mobile-hidden' : '';
        var cardsHtml = colDeals.map(function (d) {
          var orgText = d.organization_name || d.brand_name || 'No organization';
          var missingBadge = d.missing_next_action
            ? '<span class="sz-c3-badge sz-c3-badge-danger" title="Missing next activity">No next activity</span>'
            : '';
          var ageBadge = d.is_aging
            ? '<span class="sz-c3-badge sz-c3-badge-aging" title="Exceeds stage max age">Aging ' + esc(d.days_in_stage) + 'd</span>'
            : '';
          var nextLine = d.next_action
            ? '<div style="font-size:11.5px;color:var(--text-secondary);">Next: ' + esc(d.next_action) + (d.next_action_due ? ' (' + esc(String(d.next_action_due).slice(0, 10)) + ')' : '') + '</div>'
            : '';
          return (
            '<article class="sz-c3-deal-card" draggable="' + (state.canEdit ? 'true' : 'false') + '" data-deal-id="' + esc(d.id) + '">' +
              '<div class="sz-c3-deal-top">' +
                '<button type="button" class="sz-c3-deal-title" data-c3-open-deal="' + esc(d.id) + '">' + esc(d.lead_name) + '</button>' +
                '<span class="br-badge sz-c3-num">' + esc(d.v2_score || d.lead_score || 0) + ' pts</span>' +
              '</div>' +
              '<div class="sz-c3-deal-org">' + esc(orgText) + '</div>' +
              '<div class="sz-c3-deal-meta">' +
                '<strong class="sz-c3-num">' + fmtMoney(d.currency, d.estimated_budget) + '</strong>' +
                '<span class="sz-c3-owner-chip"><span class="sz-c3-avatar">' + esc(d.owner_initials || '?') + '</span><span>' + esc(d.owner_name || 'Unassigned') + '</span></span>' +
              '</div>' +
              (missingBadge || ageBadge ? '<div class="sz-c3-deal-flags">' + missingBadge + ageBadge + '</div>' : '') +
              nextLine +
              '<div class="sz-c3-deal-actions">' +
                '<button type="button" class="br-btn" style="padding:3px 9px;font-size:11px;" data-c3-open-deal="' + esc(d.id) + '">Open</button>' +
                (state.canEdit ? '<button type="button" class="br-btn" style="padding:3px 9px;font-size:11px;" data-c3-move-deal="' + esc(d.id) + '">Move...</button>' : '') +
              '</div>' +
            '</article>'
          );
        }).join('');
        return (
          '<section class="sz-c3-col' + hideMobile + '" data-c3-stage="' + esc(st.stage_key) + '">' +
            '<header class="sz-c3-col-head">' +
              '<div>' +
                '<div class="sz-c3-col-title">' + esc(st.label) + ' (' + colDeals.length + ')</div>' +
                '<div class="sz-c3-col-meta sz-c3-num">' + esc(st.probability_pct) + '% · Weighted $' + Math.round(weighted).toLocaleString('en-US') + '</div>' +
              '</div>' +
            '</header>' +
            '<div class="sz-c3-col-cards" data-c3-drop-stage="' + esc(st.stage_key) + '">' +
              (cardsHtml || '<div style="font-size:12px;color:var(--text-secondary);padding:6px 2px;">No deals</div>') +
            '</div>' +
          '</section>'
        );
      }).join('');
    }

    function renderTable() {
      if (!tableBodyEl) return;
      var list = filteredDeals();
      tableBodyEl.innerHTML = list.map(function (d) {
        var st = stageByKey(d.stage);
        var nextCell = d.missing_next_action
          ? '<span class="sz-c3-badge sz-c3-badge-danger">No next activity</span>'
          : esc(d.next_action || '-');
        var ageCell = d.is_aging
          ? '<span class="sz-c3-badge sz-c3-badge-aging">' + esc(d.days_in_stage) + 'd</span>'
          : '<span class="sz-c3-num">' + esc(d.days_in_stage || 0) + 'd</span>';
        return (
          '<tr>' +
            '<td><button type="button" class="sz-c3-deal-title" data-c3-open-deal="' + esc(d.id) + '">' + esc(d.lead_name) + '</button></td>' +
            '<td>' + esc(d.organization_name || d.brand_name || '-') + '</td>' +
            '<td><span class="br-badge">' + esc(st ? st.label : d.stage) + '</span></td>' +
            '<td class="sz-c3-num">' + fmtMoney(d.currency, d.estimated_budget) + '</td>' +
            '<td>' + esc(d.owner_name || 'Unassigned') + '</td>' +
            '<td>' + nextCell + '</td>' +
            '<td>' + ageCell + '</td>' +
            '<td><div style="display:flex;gap:6px;flex-wrap:wrap;">' +
              '<button type="button" class="br-btn" style="padding:3px 9px;font-size:11px;" data-c3-open-deal="' + esc(d.id) + '">Record</button>' +
              (state.canEdit ? '<button type="button" class="br-btn" style="padding:3px 9px;font-size:11px;" data-c3-move-deal="' + esc(d.id) + '">Move</button>' : '') +
            '</div></td>' +
          '</tr>'
        );
      }).join('') || '<tr><td colspan="8" style="color:var(--text-secondary);">No deals match the current filter.</td></tr>';
    }

    function renderActiveView() {
      if (state.view === 'table') {
        if (boardEl) boardEl.hidden = true;
        if (mobileNavEl) mobileNavEl.style.display = 'none';
        if (tableWrapEl) tableWrapEl.hidden = false;
        renderTable();
      } else {
        if (boardEl) boardEl.hidden = false;
        if (mobileNavEl) mobileNavEl.style.display = '';
        if (tableWrapEl) tableWrapEl.hidden = true;
        renderBoard();
      }
    }

    function reloadBoardData() {
      jsonResp(apiFetch('/crm/api/v3/deals/board')).then(function (res) {
        if (res.ok && res.data.ok) {
          state.stages = res.data.stages || state.stages;
          state.deals = res.data.deals || [];
          renderActiveView();
        }
      });
    }

    /* Missing Fields / Move Deal Modal */
    var moveModal = el('c3-move-modal');
    var moveForm = el('c3-move-form');
    var moveErr = el('c3-move-err');
    var moveStageSel = el('c3-move-stage');
    var movePromptNote = el('c3-move-prompt-note');

    function syncMoveFields(deal, targetStage, missingFields, requiresNext) {
      var st = stageByKey(targetStage) || {};
      var req = (missingFields && missingFields.length) ? missingFields : (st.required_fields || []);
      var needNext = Boolean(requiresNext || st.requires_next_action);
      var isLost = targetStage === 'lost';
      var map = {
        'c3-wrap-org': req.indexOf('organization_id') >= 0,
        'c3-wrap-budget': req.indexOf('estimated_budget') >= 0,
        'c3-wrap-person': req.indexOf('primary_person_id') >= 0,
        'c3-wrap-next': needNext || req.indexOf('next_action') >= 0,
        'c3-wrap-lost': isLost || req.indexOf('lost_reason') >= 0
      };
      // If user clicked "Move..." directly, show org/budget/next_action when stage requires them or always allow editing when opened manually
      Object.keys(map).forEach(function (wid) {
        var w = el(wid);
        if (w) w.hidden = !map[wid];
      });
      if (movePromptNote) {
        if (missingFields && missingFields.length) {
          movePromptNote.textContent = 'Complete the missing required fields to move into "' + (st.label || targetStage) + '":';
          movePromptNote.hidden = false;
        } else if (isLost) {
          movePromptNote.textContent = 'Please provide a reason for marking this deal Lost.';
          movePromptNote.hidden = false;
        } else {
          movePromptNote.hidden = true;
        }
      }
    }

    function openMoveModal(dealId, presetStage, missingFields, requiresNext, errText) {
      var deal = dealById(dealId);
      if (!deal || !moveModal) return;
      el('c3-move-deal-id').value = deal.id;
      el('c3-move-heading').textContent = 'Move Deal: ' + (deal.lead_name || ('#' + deal.id));
      var target = presetStage || deal.stage;
      if (moveStageSel) moveStageSel.value = target;
      if (el('c3-move-org')) el('c3-move-org').value = deal.organization_id || '';
      if (el('c3-move-budget')) el('c3-move-budget').value = deal.estimated_budget || '';
      if (el('c3-move-next')) el('c3-move-next').value = deal.next_action || '';
      if (el('c3-move-due')) el('c3-move-due').value = deal.next_action_due ? String(deal.next_action_due).slice(0, 10) : '';
      if (el('c3-move-lost')) el('c3-move-lost').value = deal.lost_reason || '';
      if (moveErr) moveErr.textContent = errText || '';
      syncMoveFields(deal, target, missingFields, requiresNext);
      moveModal.hidden = false;
    }

    function attemptMoveDeal(dealId, targetStage, extraPayload) {
      var body = Object.assign({ stage: targetStage }, extraPayload || {});
      return jsonResp(apiFetch('/crm/api/v3/deals/' + encodeURIComponent(dealId) + '/move', {
        method: 'POST',
        body: JSON.stringify(body)
      })).then(function (res) {
        if (res.status === 422 && res.data && res.data.code === 'missing_required_fields') {
          openMoveModal(
            dealId,
            targetStage,
            res.data.missing_fields || [],
            Boolean(res.data.requires_next_action),
            res.data.error || 'Missing required fields.'
          );
          return false;
        }
        if (!res.ok) {
          if (moveModal && !moveModal.hidden && moveErr) {
            moveErr.textContent = (res.data && res.data.error) || 'Could not move deal.';
          } else {
            toast((res.data && res.data.error) || 'Could not move deal.', 'error');
          }
          return false;
        }
        if (moveModal) moveModal.hidden = true;
        toast('Deal moved to ' + targetStage + '.');
        reloadBoardData();
        return true;
      });
    }

    if (moveStageSel) {
      moveStageSel.addEventListener('change', function () {
        var did = el('c3-move-deal-id').value;
        syncMoveFields(dealById(did) || {}, moveStageSel.value, null, false);
      });
    }
    if (el('c3-move-close')) {
      el('c3-move-close').addEventListener('click', function () { if (moveModal) moveModal.hidden = true; });
    }
    if (moveForm) {
      moveForm.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var did = el('c3-move-deal-id').value;
        var payload = {};
        if (el('c3-move-org') && el('c3-move-org').value) payload.organization_id = Number(el('c3-move-org').value);
        if (el('c3-move-budget') && el('c3-move-budget').value !== '') payload.estimated_budget = el('c3-move-budget').value;
        if (el('c3-move-next') && el('c3-move-next').value.trim()) payload.next_action = el('c3-move-next').value.trim();
        if (el('c3-move-due') && el('c3-move-due').value) payload.next_action_due = el('c3-move-due').value;
        if (el('c3-move-lost') && el('c3-move-lost').value.trim()) payload.lost_reason = el('c3-move-lost').value.trim();
        attemptMoveDeal(did, moveStageSel.value, payload);
      });
    }

    /* 3-Column Deal Drawer */
    var drawerBackdrop = el('c3-deal-drawer-backdrop');
    var drawerContent = el('c3-deal-drawer-body');
    var drawerTitle = el('c3-deal-drawer-title');

    function renderDealDrawer(payload) {
      state.activeDealData = payload;
      var rec = payload.record || {};
      var rel = payload.related || {};
      var stream = payload.activity_stream || [];
      if (drawerTitle) drawerTitle.textContent = (rec.lead_name || ('Deal #' + rec.id)) + ' · ' + String(rec.stage || '').toUpperCase();
      var orgOpts = '<option value="">-- None --</option>' + state.orgs.map(function (o) {
        return '<option value="' + esc(o.id) + '"' + (Number(rec.organization_id) === Number(o.id) ? ' selected' : '') + '>' + esc(o.name) + '</option>';
      }).join('');
      var streamHtml = stream.map(function (s) {
        return '<div class="sz-c3-stream-item" data-c3-skind="' + esc(s.kind) + '">' +
          '<div style="display:flex;justify-content:space-between;gap:8px;font-size:12px;">' +
            '<strong>' + esc(s.title) + '</strong>' +
            '<span class="sz-c3-num" style="color:var(--text-secondary);">' + esc(fmtDateShort(s.ts)) + '</span>' +
          '</div>' +
          (s.detail ? '<div style="font-size:12px;color:var(--text-secondary);margin-top:3px;">' + esc(s.detail) + '</div>' : '') +
        '</div>';
      }).join('') || '<div style="font-size:12.5px;color:var(--text-secondary);">No activity recorded yet.</div>';

      var propHtml = (rel.proposals || []).map(function (pr) {
        var signBtn = (pr.status === 'draft' || pr.status === 'sent') && state.canEdit
          ? '<button type="button" class="br-btn" style="padding:2px 8px;font-size:11px;" data-c3-sign-prop="' + esc(pr.id) + '">Sign (Chain A)</button>'
          : '';
        return '<div class="sz-c3-related-row"><span><strong>' + esc(pr.title) + '</strong> · ' + esc(pr.status) + '</span>' + signBtn + '</div>';
      }).join('') || '<div style="font-size:12px;color:var(--text-secondary);">No proposals yet.</div>';

      var peopleHtml = (rel.people || []).map(function (p) {
        return '<div class="sz-c3-related-row"><a href="/crm/people/' + esc(p.id) + '">' + esc(p.full_name) + '</a><span class="br-badge">' + esc(p.email || 'no email') + '</span></div>';
      }).join('') || '<div style="font-size:12px;color:var(--text-secondary);">No people linked.</div>';

      drawerContent.innerHTML =
        '<div class="sz-c3-record-head">' +
          '<div class="sz-c3-quick-actions">' +
            '<button type="button" class="br-btn" id="c3-dr-log-call">Log call</button>' +
            '<button type="button" class="br-btn" id="c3-dr-copy-book">Copy booking link</button>' +
            '<button type="button" class="br-btn" id="c3-dr-draft-email">Draft email</button>' +
            '<button type="button" class="br-btn" id="c3-dr-create-prop">Create proposal</button>' +
            '<button type="button" class="br-btn" id="c3-dr-add-task">Add task</button>' +
          '</div>' +
          (state.canEdit ? '<button type="button" class="br-btn br-btn-primary" data-c3-move-deal="' + esc(rec.id) + '">Move Stage...</button>' : '') +
        '</div>' +
        '<div class="sz-c3-record-grid">' +
          '<div class="br-card sz-c3-col-panel">' +
            '<h3 style="margin:0;font-size:14px;">Deal Fields</h3>' +
            '<form id="c3-deal-patch-form" style="display:flex;flex-direction:column;gap:8px;">' +
              '<div class="sz-c3-inline-field"><label for="c3-df-name">Deal Name</label><input id="c3-df-name" name="lead_name" class="br-input" value="' + esc(rec.lead_name || '') + '"></div>' +
              '<div class="sz-c3-inline-field"><label for="c3-df-brand">Brand</label><input id="c3-df-brand" name="brand_name" class="br-input" value="' + esc(rec.brand_name || '') + '"></div>' +
              '<div class="sz-c3-inline-field"><label for="c3-df-email">Contact Email</label><input id="c3-df-email" name="contact_email" type="email" class="br-input" value="' + esc(rec.contact_email || '') + '"></div>' +
              '<div class="sz-c3-inline-field"><label for="c3-df-budget">Estimated Budget</label><input id="c3-df-budget" name="estimated_budget" type="number" step="0.01" min="0" class="br-input" value="' + esc(rec.estimated_budget || 0) + '"></div>' +
              '<div class="sz-c3-inline-field"><label for="c3-df-org">Organization</label><select id="c3-df-org" name="organization_id" class="br-input">' + orgOpts + '</select></div>' +
              '<div class="sz-c3-inline-field"><label for="c3-df-next">Next Action</label><input id="c3-df-next" name="next_action" class="br-input" value="' + esc(rec.next_action || '') + '"></div>' +
              '<div class="sz-c3-inline-field"><label for="c3-df-due">Next Action Due</label><input id="c3-df-due" name="next_action_due" type="date" class="br-input" value="' + esc(rec.next_action_due ? String(rec.next_action_due).slice(0, 10) : '') + '"></div>' +
              '<div class="sz-c3-inline-field"><label for="c3-df-notes">Notes</label><textarea id="c3-df-notes" name="notes" rows="3" class="br-input">' + esc(rec.notes || '') + '</textarea></div>' +
              (state.canEdit ? '<button type="submit" class="br-btn br-btn-primary">Save Fields</button>' : '') +
              '<div id="c3-deal-patch-msg" style="font-size:12px;color:var(--text-secondary);" aria-live="polite"></div>' +
            '</form>' +
          '</div>' +
          '<div class="br-card sz-c3-col-panel">' +
            '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">' +
              '<h3 style="margin:0;font-size:14px;">Activity Stream</h3>' +
              '<div style="display:flex;gap:4px;flex-wrap:wrap;">' +
                '<button type="button" class="br-btn br-btn-primary c3-dr-sfilt" data-kind="all" style="padding:2px 8px;font-size:11px;">All</button>' +
                '<button type="button" class="br-btn c3-dr-sfilt" data-kind="call" style="padding:2px 8px;font-size:11px;">Calls</button>' +
                '<button type="button" class="br-btn c3-dr-sfilt" data-kind="email" style="padding:2px 8px;font-size:11px;">Emails</button>' +
                '<button type="button" class="br-btn c3-dr-sfilt" data-kind="meeting" style="padding:2px 8px;font-size:11px;">Meetings</button>' +
                '<button type="button" class="br-btn c3-dr-sfilt" data-kind="stage" style="padding:2px 8px;font-size:11px;">Stage</button>' +
              '</div>' +
            '</div>' +
            '<div class="sz-c3-stream-list" id="c3-dr-stream-list">' + streamHtml + '</div>' +
            (state.canEdit ? (
              '<form id="c3-dr-note-form" style="display:flex;gap:8px;">' +
                '<input id="c3-dr-note-in" class="br-input" placeholder="Add a note..." required>' +
                '<button type="submit" class="br-btn">Post</button>' +
              '</form>'
            ) : '') +
          '</div>' +
          '<div class="br-card sz-c3-col-panel">' +
            '<h3 style="margin:0;font-size:14px;">Related Records</h3>' +
            '<div class="sz-c3-related-list">' +
              (rec.organization_id ? '<div class="sz-c3-related-row"><a href="/crm/organizations/' + esc(rec.organization_id) + '">' + esc(rec.organization_name || 'Organization') + '</a><span class="br-badge">Org</span></div>' : '') +
              '<div><strong style="font-size:12px;">People</strong>' + peopleHtml + '</div>' +
              '<div><strong style="font-size:12px;">Proposals</strong>' + propHtml + '</div>' +
            '</div>' +
          '</div>' +
        '</div>';

      var patchForm = el('c3-deal-patch-form');
      if (patchForm) {
        patchForm.addEventListener('submit', function (ev) {
          ev.preventDefault();
          var fd = new FormData(patchForm);
          var out = {};
          fd.forEach(function (v, k) { out[k] = v; });
          jsonResp(apiFetch('/crm/api/v3/records/deal/' + encodeURIComponent(rec.id), {
            method: 'PATCH',
            body: JSON.stringify(out)
          })).then(function (res) {
            var msg = el('c3-deal-patch-msg');
            if (!res.ok) {
              if (msg) msg.textContent = res.data.error || 'Save failed.';
              return;
            }
            if (msg) msg.textContent = 'Saved.';
            toast('Deal updated.');
            reloadBoardData();
          });
        });
      }

      var noteForm = el('c3-dr-note-form');
      if (noteForm) {
        noteForm.addEventListener('submit', function (ev) {
          ev.preventDefault();
          var bodyTxt = (el('c3-dr-note-in').value || '').trim();
          if (!bodyTxt) return;
          jsonResp(apiFetch('/api/chatter/lead/' + encodeURIComponent(rec.id) + '/message', {
            method: 'POST',
            body: JSON.stringify({ body: bodyTxt })
          })).then(function (res) {
            if (res.ok) openDealDrawer(rec.id);
          });
        });
      }

      drawerContent.querySelectorAll('.c3-dr-sfilt').forEach(function (btn) {
        btn.addEventListener('click', function () {
          drawerContent.querySelectorAll('.c3-dr-sfilt').forEach(function (b) { b.classList.remove('br-btn-primary'); });
          btn.classList.add('br-btn-primary');
          var k = btn.getAttribute('data-kind');
          drawerContent.querySelectorAll('#c3-dr-stream-list .sz-c3-stream-item').forEach(function (item) {
            item.hidden = !(k === 'all' || item.getAttribute('data-c3-skind') === k);
          });
        });
      });

      if (el('c3-dr-log-call')) el('c3-dr-log-call').addEventListener('click', function () { openLogCallModal('deal', rec.id, function () { openDealDrawer(rec.id); reloadBoardData(); }); });
      if (el('c3-dr-copy-book')) el('c3-dr-copy-book').addEventListener('click', function () { copyToClipboard(payload.booking_url, 'Booking link'); });
      if (el('c3-dr-draft-email')) el('c3-dr-draft-email').addEventListener('click', function () { openDraftEmailModal({ leadId: rec.id, subject: 'StoryZenic x ' + (rec.brand_name || rec.lead_name || '') }); });
      if (el('c3-dr-create-prop')) el('c3-dr-create-prop').addEventListener('click', function () { openCreateProposalModal([{ id: rec.id, lead_name: rec.lead_name }], rec.id, function () { openDealDrawer(rec.id); }); });
      if (el('c3-dr-add-task')) el('c3-dr-add-task').addEventListener('click', function () { openAddTaskModal('Deal #' + rec.id + ': ' + (rec.lead_name || '')); });
    }

    function openDealDrawer(dealId) {
      if (!drawerBackdrop || !drawerContent) return;
      state.activeDealId = dealId;
      drawerContent.innerHTML = '<div style="padding:20px;color:var(--text-secondary);">Loading deal record...</div>';
      drawerBackdrop.hidden = false;
      jsonResp(apiFetch('/crm/api/v3/records/deal/' + encodeURIComponent(dealId))).then(function (res) {
        if (!res.ok || !res.data.ok) {
          drawerContent.innerHTML = '<div style="padding:20px;color:var(--st-danger);">' + esc((res.data && res.data.error) || 'Failed to load deal.') + '</div>';
          return;
        }
        renderDealDrawer(res.data);
      });
    }

    if (el('c3-deal-drawer-close')) {
      el('c3-deal-drawer-close').addEventListener('click', function () { if (drawerBackdrop) drawerBackdrop.hidden = true; });
    }

    if (viewBoardBtn) viewBoardBtn.addEventListener('click', function () {
      state.view = 'board';
      viewBoardBtn.classList.add('br-btn-primary');
      if (viewTableBtn) viewTableBtn.classList.remove('br-btn-primary');
      renderActiveView();
    });
    if (viewTableBtn) viewTableBtn.addEventListener('click', function () {
      state.view = 'table';
      viewTableBtn.classList.add('br-btn-primary');
      if (viewBoardBtn) viewBoardBtn.classList.remove('br-btn-primary');
      renderActiveView();
    });
    if (searchIn) searchIn.addEventListener('input', function () { state.q = searchIn.value.trim().toLowerCase(); renderActiveView(); });
    if (ownerSel) ownerSel.addEventListener('change', function () { state.ownerId = ownerSel.value; renderActiveView(); });

    root.addEventListener('click', function (ev) {
      var t = ev.target && ev.target.closest ? ev.target.closest('[data-c3-mstage],[data-c3-open-deal],[data-c3-move-deal],[data-c3-sign-prop]') : null;
      if (!t) return;
      if (t.hasAttribute('data-c3-mstage')) {
        state.mobileStage = t.getAttribute('data-c3-mstage');
        renderBoard();
      } else if (t.hasAttribute('data-c3-open-deal')) {
        openDealDrawer(t.getAttribute('data-c3-open-deal'));
      } else if (t.hasAttribute('data-c3-move-deal')) {
        openMoveModal(t.getAttribute('data-c3-move-deal'));
      } else if (t.hasAttribute('data-c3-sign-prop')) {
        var pid = t.getAttribute('data-c3-sign-prop');
        jsonResp(apiFetch('/crm/api/v3/proposals/' + encodeURIComponent(pid) + '/sign', { method: 'POST', body: '{}' })).then(function (res) {
          if (!res.ok) return toast((res.data && res.data.error) || 'Could not sign proposal.', 'error');
          toast('Proposal signed (Chain A triggered).');
          if (state.activeDealId) openDealDrawer(state.activeDealId);
          reloadBoardData();
        });
      }
    });

    /* Drag & drop between stage columns */
    var dragDealId = null;
    if (boardEl) {
      boardEl.addEventListener('dragstart', function (ev) {
        var card = ev.target && ev.target.closest ? ev.target.closest('.sz-c3-deal-card') : null;
        if (!card) return;
        dragDealId = card.getAttribute('data-deal-id');
        if (ev.dataTransfer) ev.dataTransfer.setData('text/plain', dragDealId);
      });
      boardEl.addEventListener('dragover', function (ev) {
        var col = ev.target && ev.target.closest ? ev.target.closest('.sz-c3-col') : null;
        if (!col || !dragDealId) return;
        ev.preventDefault();
        col.classList.add('drag-over');
      });
      boardEl.addEventListener('dragleave', function (ev) {
        var col = ev.target && ev.target.closest ? ev.target.closest('.sz-c3-col') : null;
        if (col) col.classList.remove('drag-over');
      });
      boardEl.addEventListener('drop', function (ev) {
        var col = ev.target && ev.target.closest ? ev.target.closest('.sz-c3-col') : null;
        if (!col || !dragDealId) return;
        ev.preventDefault();
        col.classList.remove('drag-over');
        var stage = col.getAttribute('data-c3-stage');
        var did = dragDealId;
        dragDealId = null;
        var deal = dealById(did);
        if (deal && deal.stage !== stage) attemptMoveDeal(did, stage, {});
      });
    }

    var newDealBtn = el('c3-new-deal-btn');
    if (newDealBtn) {
      newDealBtn.addEventListener('click', function () {
        openQuickModal({
          title: 'New Deal',
          html:
            '<form style="display:flex;flex-direction:column;gap:10px;">' +
              '<div class="sz-c3-inline-field"><label for="c3-nd-name">Deal / Contact Name *</label><input id="c3-nd-name" name="lead_name" class="br-input" required placeholder="Alex Rivera"></div>' +
              '<div class="sz-c3-inline-field"><label for="c3-nd-brand">Brand / Channel</label><input id="c3-nd-brand" name="brand_name" class="br-input" placeholder="Rivera Tech"></div>' +
              '<div class="sz-c3-inline-field"><label for="c3-nd-email">Email</label><input id="c3-nd-email" name="contact_email" type="email" class="br-input" placeholder="alex@riveratech.io"></div>' +
              '<div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">' +
                '<div class="sz-c3-inline-field"><label for="c3-nd-budget">Estimated Budget</label><input id="c3-nd-budget" name="estimated_budget" type="number" min="0" step="0.01" class="br-input" value="2500"></div>' +
                '<div class="sz-c3-inline-field"><label for="c3-nd-cur">Currency</label><select id="c3-nd-cur" name="currency" class="br-input"><option value="USD">USD</option><option value="BDT">BDT</option><option value="EUR">EUR</option><option value="GBP">GBP</option></select></div>' +
              '</div>' +
              '<div style="display:flex;justify-content:flex-end;gap:8px;">' +
                '<button type="button" class="br-btn c3-qa-cancel">Cancel</button>' +
                '<button type="submit" class="br-btn br-btn-primary">Create Deal</button>' +
              '</div>' +
            '</form>',
          onSubmit: function (form, setErr, close) {
            var fd = new FormData(form);
            var payload = {};
            fd.forEach(function (v, k) { if (String(v).trim() !== '') payload[k] = String(v).trim(); });
            jsonResp(apiFetch('/crm/api/leads', { method: 'POST', body: JSON.stringify(payload) })).then(function (res) {
              if (!res.ok) return setErr(res.data.error || 'Could not create deal.');
              close();
              toast('Deal created.');
              reloadBoardData();
            });
          }
        });
      });
    }

    renderActiveView();
  }

  /* ========================================================================
   * 2. 3-Column Record View (Organization & Person pages)
   * ======================================================================== */
  function initRecordPage() {
    var root = el('sz-c3-record-root');
    if (!root) return;
    var kind = root.getAttribute('data-kind');
    var recId = root.getAttribute('data-record-id');
    var boot = readBootstrap('c3-record-bootstrap') || {};
    var rec = boot.record || {};
    var rel = boot.related || {};

    var patchForm = el('c3-record-patch-form');
    if (patchForm) {
      patchForm.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var fd = new FormData(patchForm);
        var payload = {};
        fd.forEach(function (v, k) { payload[k] = v; });
        jsonResp(apiFetch('/crm/api/v3/records/' + encodeURIComponent(kind) + '/' + encodeURIComponent(recId), {
          method: 'PATCH',
          body: JSON.stringify(payload)
        })).then(function (res) {
          var statusEl = el('c3-record-patch-status');
          if (!res.ok) {
            if (statusEl) statusEl.textContent = res.data.error || 'Save failed.';
            return;
          }
          if (statusEl) statusEl.textContent = 'Saved.';
          toast('Record updated.');
        });
      });
    }

    root.querySelectorAll('.c3-stream-tab').forEach(function (tab) {
      tab.addEventListener('click', function () {
        root.querySelectorAll('.c3-stream-tab').forEach(function (t) {
          t.setAttribute('aria-selected', 'false');
          t.classList.remove('br-btn-primary');
        });
        tab.setAttribute('aria-selected', 'true');
        tab.classList.add('br-btn-primary');
        var k = tab.getAttribute('data-kind');
        root.querySelectorAll('#c3-record-stream .sz-c3-stream-item').forEach(function (item) {
          item.hidden = !(k === 'all' || item.getAttribute('data-kind') === k);
        });
      });
    });

    var noteForm = el('c3-record-note-form');
    if (noteForm) {
      noteForm.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var bodyTxt = (el('c3-record-note-in').value || '').trim();
        if (!bodyTxt) return;
        var entityType = kind === 'deal' ? 'lead' : kind;
        jsonResp(apiFetch('/api/chatter/' + encodeURIComponent(entityType) + '/' + encodeURIComponent(recId) + '/message', {
          method: 'POST',
          body: JSON.stringify({ body: bodyTxt })
        })).then(function (res) {
          if (res.ok) window.location.reload();
        });
      });
    }

    if (el('c3-qa-log-call')) {
      el('c3-qa-log-call').addEventListener('click', function () {
        openLogCallModal(kind, recId, function () { window.location.reload(); });
      });
    }
    if (el('c3-qa-copy-booking')) {
      el('c3-qa-copy-booking').addEventListener('click', function () {
        copyToClipboard(boot.booking_url || '', 'Booking link');
      });
    }
    if (el('c3-qa-draft-email')) {
      el('c3-qa-draft-email').addEventListener('click', function () {
        var firstDeal = (rel.deals || [])[0];
        openDraftEmailModal({
          leadId: firstDeal ? firstDeal.id : '',
          personId: kind === 'person' ? recId : ((rel.people || [])[0] ? rel.people[0].id : ''),
          subject: 'StoryZenic x ' + (rec.name || rec.full_name || '')
        });
      });
    }
    if (el('c3-qa-create-proposal')) {
      el('c3-qa-create-proposal').addEventListener('click', function () {
        var deals = rel.deals || [];
        openCreateProposalModal(deals, deals[0] ? deals[0].id : '', function () { window.location.reload(); });
      });
    }
    if (el('c3-qa-add-task')) {
      el('c3-qa-add-task').addEventListener('click', function () {
        openAddTaskModal(kind + ' #' + recId + ': ' + (rec.name || rec.full_name || ''));
      });
    }
  }

  /* ========================================================================
   * 3. Contact & Lead Database (Saved Views, AND/OR Filters, Column Picker, CSV Import Dedupe Preview)
   * ======================================================================== */
  function initContactsTools() {
    var root = el('sz-c3-contacts-root');
    if (!root) return;
    var kind = root.getAttribute('data-kind') || 'lead';
    var viewSel = el('c3-saved-view-sel');
    var saveViewBtn = el('c3-save-view-btn');
    var delViewBtn = el('c3-del-view-btn');
    var qIn = el('c3-flt-q');
    var stageSel = el('c3-flt-stage');
    var ownerSel = el('c3-flt-owner');
    var logicSel = el('c3-flt-logic');
    var applyBtn = el('c3-flt-apply');
    var colBtn = el('c3-col-picker-btn');
    var colPicker = el('c3-col-picker');
    var tbody = el('c3-contacts-tbody');

    function loadSavedViews(selectId) {
      if (!viewSel) return;
      jsonResp(apiFetch('/crm/api/v3/views')).then(function (res) {
        if (!res.ok || !res.data.ok) return;
        var views = res.data.views || [];
        viewSel.innerHTML = '<option value="">Saved Views...</option>' + views.map(function (v) {
          return '<option value="' + esc(v.id) + '" data-cfg="' + esc(JSON.stringify(v.config_json || {})) + '"' +
            (String(v.id) === String(selectId || '') ? ' selected' : '') + '>' + esc(v.name) + '</option>';
        }).join('');
      });
    }

    function applyColumnVisibility() {
      if (!colPicker) return;
      var checks = {};
      colPicker.querySelectorAll('input[type="checkbox"]').forEach(function (cb) {
        checks[cb.value] = cb.checked;
      });
      document.querySelectorAll('[data-c3-col]').forEach(function (cell) {
        var k = cell.getAttribute('data-c3-col');
        if (checks.hasOwnProperty(k)) cell.hidden = !checks[k];
      });
    }

    function runContactsFilter() {
      if (!tbody) return;
      var params = new URLSearchParams();
      params.set('kind', kind);
      if (qIn && qIn.value.trim()) params.set('q', qIn.value.trim());
      if (stageSel && stageSel.value) params.set('stage', stageSel.value);
      if (ownerSel && ownerSel.value) params.set('owner_id', ownerSel.value);
      if (logicSel && logicSel.value) params.set('logic', logicSel.value);
      jsonResp(apiFetch('/crm/api/v3/contacts?' + params.toString())).then(function (res) {
        if (!res.ok || !res.data.ok) return;
        var rows = res.data.rows || [];
        if (kind === 'person') {
          tbody.innerHTML = rows.map(function (p) {
            return '<tr>' +
              '<td data-c3-col="name"><a href="/crm/people/' + esc(p.id) + '" style="font-weight:600;">' + esc(p.full_name) + '</a></td>' +
              '<td data-c3-col="email" class="sz-c3-num">' + esc(p.email || '-') + '</td>' +
              '<td data-c3-col="role">' + esc(p.role_title || '-') + '</td>' +
              '<td data-c3-col="orgs">' + esc(p.organization_names || '-') + '</td>' +
              '<td data-c3-col="consent"><span class="br-badge">' + esc(p.consent_basis || 'none') + '</span></td>' +
            '</tr>';
          }).join('') || '<tr><td colspan="5" style="color:var(--text-secondary);">No matching contacts.</td></tr>';
        } else {
          tbody.innerHTML = rows.map(function (l) {
            return '<tr>' +
              '<td data-c3-col="name"><strong>' + esc(l.lead_name) + '</strong><div style="font-size:11.5px;color:var(--text-muted);">' + esc(l.brand_name || '') + (l.contact_email ? ' · ' + esc(l.contact_email) : '') + '</div></td>' +
              '<td data-c3-col="stage"><span class="br-badge">' + esc(l.stage) + '</span></td>' +
              '<td data-c3-col="budget" class="sz-c3-num">' + fmtMoney(l.currency, l.estimated_budget) + '</td>' +
              '<td data-c3-col="owner">' + esc(l.owner_name || 'Unassigned') + '</td>' +
              '<td data-c3-col="next">' + esc(l.next_action || '-') + '</td>' +
            '</tr>';
          }).join('') || '<tr><td colspan="5" style="color:var(--text-secondary);">No matching leads.</td></tr>';
        }
        applyColumnVisibility();
      });
    }

    if (applyBtn) applyBtn.addEventListener('click', runContactsFilter);
    if (colBtn && colPicker) {
      colBtn.addEventListener('click', function () { colPicker.hidden = !colPicker.hidden; });
      colPicker.addEventListener('change', applyColumnVisibility);
    }

    if (viewSel) {
      viewSel.addEventListener('change', function () {
        var opt = viewSel.options[viewSel.selectedIndex];
        if (!opt || !opt.value) return;
        try {
          var cfg = JSON.parse(opt.getAttribute('data-cfg') || '{}');
          if (qIn) qIn.value = cfg.q || '';
          if (stageSel) stageSel.value = cfg.stage || '';
          if (ownerSel) ownerSel.value = cfg.owner_id || '';
          if (logicSel) logicSel.value = cfg.logic || 'and';
          if (colPicker && Array.isArray(cfg.columns)) {
            colPicker.querySelectorAll('input[type="checkbox"]').forEach(function (cb) {
              cb.checked = cfg.columns.indexOf(cb.value) >= 0;
            });
          }
          runContactsFilter();
        } catch (e) {}
      });
    }

    if (saveViewBtn) {
      saveViewBtn.addEventListener('click', function () {
        var name = window.prompt('Save current filter & column view as:');
        if (!name || !name.trim()) return;
        var cols = [];
        if (colPicker) {
          colPicker.querySelectorAll('input[type="checkbox"]:checked').forEach(function (cb) { cols.push(cb.value); });
        }
        jsonResp(apiFetch('/crm/api/v3/views', {
          method: 'POST',
          body: JSON.stringify({
            name: name.trim(),
            view_type: 'table',
            config_json: {
              kind: kind,
              q: qIn ? qIn.value.trim() : '',
              stage: stageSel ? stageSel.value : '',
              owner_id: ownerSel ? ownerSel.value : '',
              logic: logicSel ? logicSel.value : 'and',
              columns: cols
            }
          })
        })).then(function (res) {
          if (!res.ok) return toast((res.data && res.data.error) || 'Could not save view.', 'error');
          toast('Saved view created.');
          loadSavedViews(res.data.view && res.data.view.id);
        });
      });
    }

    if (delViewBtn && viewSel) {
      delViewBtn.addEventListener('click', function () {
        var vid = viewSel.value;
        if (!vid) return;
        jsonResp(apiFetch('/crm/api/v3/views/' + encodeURIComponent(vid), { method: 'DELETE' })).then(function (res) {
          if (!res.ok) return toast((res.data && res.data.error) || 'Could not delete view.', 'error');
          toast('Saved view deleted.');
          loadSavedViews('');
        });
      });
    }

    /* CSV Import Dedupe Preview */
    var prevBtn = el('c3-csv-preview-btn');
    var impModal = el('c3-import-preview-modal');
    if (prevBtn && impModal) {
      prevBtn.addEventListener('click', function () { impModal.hidden = false; });
    }
    if (el('c3-imp-close') && impModal) {
      el('c3-imp-close').addEventListener('click', function () { impModal.hidden = true; });
    }
    var runPrevBtn = el('c3-imp-run-preview');
    if (runPrevBtn) {
      runPrevBtn.addEventListener('click', function () {
        var txt = (el('c3-imp-csv-text').value || '').trim();
        var outBox = el('c3-imp-preview-out');
        if (!txt) return toast('Paste CSV text first.', 'warn');
        jsonResp(apiFetch('/crm/api/v3/contacts/import-preview', {
          method: 'POST',
          body: JSON.stringify({ csv_text: txt })
        })).then(function (res) {
          if (!res.ok) {
            if (outBox) outBox.innerHTML = '<div style="color:var(--st-danger);">' + esc((res.data && res.data.error) || 'Preview failed.') + '</div>';
            return;
          }
          var d = res.data;
          var rowsHtml = (d.rows || []).slice(0, 50).map(function (r) {
            var cls = r.status === 'new' ? 'sz-c3-badge-ok' : (r.status === 'duplicate' ? 'sz-c3-badge-aging' : 'sz-c3-badge-danger');
            return '<tr><td>' + esc((r.cleaned && r.cleaned.name) || '-') + '</td>' +
              '<td class="sz-c3-num">' + esc((r.cleaned && r.cleaned.email) || '-') + '</td>' +
              '<td><span class="sz-c3-badge ' + cls + '">' + esc(r.status) + '</span></td>' +
              '<td>' + esc(r.match_reason || 'ready') + '</td></tr>';
          }).join('');
          if (outBox) {
            outBox.innerHTML =
              '<div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px;">' +
                '<span class="sz-c3-badge sz-c3-badge-ok">New: ' + esc(d.new_count) + '</span>' +
                '<span class="sz-c3-badge sz-c3-badge-aging">Duplicate: ' + esc(d.duplicate_count) + '</span>' +
                '<span class="sz-c3-badge sz-c3-badge-danger">Invalid: ' + esc(d.invalid_count) + '</span>' +
              '</div>' +
              '<div class="br-table-wrap"><table class="br-table"><thead><tr><th>Name</th><th>Email</th><th>Status</th><th>Dedupe Check</th></tr></thead><tbody>' + rowsHtml + '</tbody></table></div>';
          }
          var commitBtn = el('c3-imp-commit-btn');
          if (commitBtn) commitBtn.hidden = false;
        });
      });
    }
    var commitImpBtn = el('c3-imp-commit-btn');
    if (commitImpBtn) {
      commitImpBtn.addEventListener('click', function () {
        var txt = (el('c3-imp-csv-text').value || '').trim();
        jsonResp(apiFetch('/crm/api/leads/import', {
          method: 'POST',
          body: JSON.stringify({ csv_text: txt })
        })).then(function (res) {
          if (!res.ok) return toast((res.data && res.data.error) || 'Import failed.', 'error');
          toast('Imported ' + (res.data.imported || 0) + ' record(s).');
          window.location.reload();
        });
      });
    }

    /* Proposal Sign (Chain A) on /crm?tab=proposals */
    document.addEventListener('click', function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest('[data-c3-sign-proposal]') : null;
      if (!btn) return;
      var pid = btn.getAttribute('data-c3-sign-proposal');
      jsonResp(apiFetch('/crm/api/v3/proposals/' + encodeURIComponent(pid) + '/sign', {
        method: 'POST',
        body: '{}'
      })).then(function (res) {
        if (!res.ok) return toast((res.data && res.data.error) || 'Sign failed.', 'error');
        toast('Proposal signed & Chain A started.');
        window.location.reload();
      });
    });

    try {
      var qTab = new URLSearchParams(window.location.search).get('tab');
      if (qTab && el('tab-btn-' + qTab)) el('tab-btn-' + qTab).click();
    } catch (e) {}

    loadSavedViews('');
  }

  /* ========================================================================
   * 4. Outreach v3 (Consolidated Sequences, Mailbox Health, YouTube Searches & Queue)
   * ======================================================================== */
  function initOutreachV3() {
    var root = el('sz-c3-outreach-root');
    if (!root) return;

    root.querySelectorAll('.c3-outreach-tab').forEach(function (tab) {
      tab.addEventListener('click', function () {
        root.querySelectorAll('.c3-outreach-tab').forEach(function (t) {
          t.setAttribute('aria-selected', 'false');
          t.classList.remove('br-btn-primary');
        });
        tab.setAttribute('aria-selected', 'true');
        tab.classList.add('br-btn-primary');
        var target = tab.getAttribute('data-panel');
        root.querySelectorAll('.c3-outreach-panel').forEach(function (p) {
          p.hidden = p.id !== target;
        });
      });
    });

    var seqForm = el('c3-new-sequence-form');
    if (seqForm) {
      seqForm.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var fd = new FormData(seqForm);
        var mailboxes = [];
        seqForm.querySelectorAll('input[name="mailbox_pool"]:checked').forEach(function (cb) {
          mailboxes.push(Number(cb.value));
        });
        var steps = [{
          step_order: 1,
          delay_days: Number(fd.get('step1_delay') || 0),
          subject: String(fd.get('step1_subject') || '').trim(),
          body_text: String(fd.get('step1_body') || '').trim()
        }];
        jsonResp(apiFetch('/outreach/api/v3/sequences', {
          method: 'POST',
          body: JSON.stringify({
            name: String(fd.get('name') || '').trim(),
            trigger_type: fd.get('trigger_type') || 'manual',
            mailbox_pool: mailboxes,
            steps: steps
          })
        })).then(function (res) {
          if (!res.ok) return toast((res.data && res.data.error) || 'Could not create sequence.', 'error');
          toast('Sequence created.');
          window.location.reload();
        });
      });
    }

    root.querySelectorAll('.c3-add-step-form').forEach(function (sf) {
      sf.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var sid = sf.getAttribute('data-seq-id');
        var fd = new FormData(sf);
        jsonResp(apiFetch('/outreach/api/v3/sequences/' + encodeURIComponent(sid) + '/steps', {
          method: 'POST',
          body: JSON.stringify({
            step_order: Number(fd.get('step_order') || 2),
            delay_days: Number(fd.get('delay_days') || 3),
            subject: String(fd.get('subject') || '').trim(),
            body_text: String(fd.get('body_text') || '').trim()
          })
        })).then(function (res) {
          if (!res.ok) return toast((res.data && res.data.error) || 'Could not add step.', 'error');
          toast('Sequence step saved.');
          window.location.reload();
        });
      });
    });

    var ytForm = el('c3-yt-search-form');
    if (ytForm) {
      ytForm.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var fd = new FormData(ytForm);
        jsonResp(apiFetch('/outreach/api/v3/youtube-searches', {
          method: 'POST',
          body: JSON.stringify({
            name: String(fd.get('name') || '').trim(),
            query: String(fd.get('query') || '').trim(),
            niche: String(fd.get('niche') || '').trim(),
            min_subscribers: Number(fd.get('min_subscribers') || 0),
            top_n: Number(fd.get('top_n') || 10)
          })
        })).then(function (res) {
          if (!res.ok) return toast((res.data && res.data.error) || 'Could not save YouTube search.', 'error');
          toast('Saved YouTube search.');
          window.location.reload();
        });
      });
    }

    root.addEventListener('click', function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest('[data-c3-yt-refresh],[data-c3-prospect-decide]') : null;
      if (!btn) return;
      if (btn.hasAttribute('data-c3-yt-refresh')) {
        var sid = btn.getAttribute('data-c3-yt-refresh');
        jsonResp(apiFetch('/outreach/api/v3/youtube-searches/' + encodeURIComponent(sid) + '/refresh', {
          method: 'POST',
          body: '{}'
        })).then(function (res) {
          if (!res.ok) return toast((res.data && res.data.error) || 'Refresh failed.', 'error');
          toast('YouTube search refreshed (' + (res.data.status || 'ok') + ').');
          window.location.reload();
        });
      } else if (btn.hasAttribute('data-c3-prospect-decide')) {
        var itemId = btn.getAttribute('data-c3-prospect-decide');
        var decision = btn.getAttribute('data-decision');
        var seqSel = el('c3-pq-seq-' + itemId);
        var reason = '';
        if (decision === 'reject') {
          reason = window.prompt('Rejection reason (feeds lead scoring):') || 'Not a fit';
        }
        jsonResp(apiFetch('/outreach/api/v3/prospect-queue/' + encodeURIComponent(itemId) + '/decide', {
          method: 'POST',
          body: JSON.stringify({
            decision: decision,
            sequence_id: seqSel && seqSel.value ? Number(seqSel.value) : null,
            reason: reason
          })
        })).then(function (res) {
          if (!res.ok) return toast((res.data && res.data.error) || 'Decision failed.', 'error');
          toast('Prospect ' + decision + 'd.');
          window.location.reload();
        });
      }
    });
  }

  /* ========================================================================
   * 5. AI Queue & Read-Only Business Q&A (ai_center.html)
   * ======================================================================== */
  function initAiQueueV3() {
    var root = el('sz-c3-ai-root');
    if (!root) return;

    var qaForm = el('c3-qa-form');
    var qaIn = el('c3-qa-input');
    var qaOut = el('c3-qa-output');

    function submitQa(question) {
      if (!question || !qaOut) return;
      qaOut.hidden = false;
      qaOut.innerHTML = '<span style="color:var(--text-secondary);">Querying read-only business snapshot...</span>';
      jsonResp(apiFetch('/ai/api/v3/qa', {
        method: 'POST',
        body: JSON.stringify({ question: question })
      })).then(function (res) {
        if (!res.ok || !res.data.ok) {
          qaOut.innerHTML = '<span style="color:var(--st-danger);">' + esc((res.data && res.data.error) || 'Q&A failed.') + '</span>';
          return;
        }
        var srcs = (res.data.sources || []).map(function (s) {
          return '<span class="br-badge">' + esc(s) + '</span>';
        }).join(' ');
        qaOut.innerHTML =
          '<div><strong>Answer:</strong> ' + esc(res.data.answer || '') + '</div>' +
          '<div style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">' +
            '<span class="sz-c3-badge sz-c3-badge-info">Read-only</span>' + srcs +
          '</div>';
      });
    }

    if (qaForm && qaIn) {
      qaForm.addEventListener('submit', function (ev) {
        ev.preventDefault();
        submitQa(qaIn.value.trim());
      });
    }

    root.querySelectorAll('.c3-qa-chip').forEach(function (chip) {
      chip.addEventListener('click', function () {
        var q = chip.getAttribute('data-q') || chip.textContent || '';
        if (qaIn) qaIn.value = q;
        submitQa(q);
      });
    });

    root.querySelectorAll('.c3-od-approve').forEach(function (btn) {
      btn.addEventListener('click', function () {
        jsonResp(apiFetch('/outreach/api/drafts/' + encodeURIComponent(btn.getAttribute('data-id')) + '/approve', {
          method: 'POST',
          body: '{}'
        })).then(function (res) { if (res.ok) window.location.reload(); });
      });
    });

    root.querySelectorAll('.c3-od-reject').forEach(function (btn) {
      btn.addEventListener('click', function () {
        jsonResp(apiFetch('/outreach/api/drafts/' + encodeURIComponent(btn.getAttribute('data-id')) + '/reject', {
          method: 'POST',
          body: JSON.stringify({ reason: 'Rejected in AI Queue' })
        })).then(function (res) { if (res.ok) window.location.reload(); });
      });
    });

    root.querySelectorAll('.c3-od-edit').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var did = btn.getAttribute('data-id');
        openQuickModal({
          title: 'Edit Email Draft #' + did,
          html:
            '<form style="display:flex;flex-direction:column;gap:10px;">' +
              '<div class="sz-c3-inline-field"><label for="c3-ode-subj">Subject</label>' +
                '<input id="c3-ode-subj" name="subject" class="br-input" value="' + esc(btn.getAttribute('data-subject') || '') + '" required></div>' +
              '<div class="sz-c3-inline-field"><label for="c3-ode-body">Body</label>' +
                '<textarea id="c3-ode-body" name="body_text" rows="5" class="br-input" required>' + esc(btn.getAttribute('data-body') || '') + '</textarea></div>' +
              '<div style="display:flex;justify-content:flex-end;gap:8px;">' +
                '<button type="button" class="br-btn c3-qa-cancel">Cancel</button>' +
                '<button type="submit" class="br-btn br-btn-primary">Save Draft</button>' +
              '</div>' +
            '</form>',
          onSubmit: function (form, setErr, close) {
            var fd = new FormData(form);
            jsonResp(apiFetch('/outreach/api/drafts/' + encodeURIComponent(did), {
              method: 'PATCH',
              body: JSON.stringify({ subject: fd.get('subject'), body_text: fd.get('body_text') })
            })).then(function (res) {
              if (!res.ok) return setErr((res.data && res.data.error) || 'Update failed.');
              close();
              window.location.reload();
            });
          }
        });
      });
    });
  }

  /* ========================================================================
   * 6. Executive Overview v3 (Weekly CEO Report Refresh)
   * ======================================================================== */
  function initOverviewV3() {
    var root = el('sz-c3-overview-root');
    if (!root) return;
    var genBtn = el('c3-ceo-refresh-btn');
    if (genBtn) {
      genBtn.addEventListener('click', function () {
        genBtn.disabled = true;
        jsonResp(apiFetch('/overview/api/v3/ceo-report', {
          method: 'POST',
          body: '{}'
        })).then(function (res) {
          genBtn.disabled = false;
          if (!res.ok) return toast((res.data && res.data.error) || 'Could not generate report.', 'error');
          toast('Weekly CEO Report updated.');
          window.location.reload();
        });
      });
    }
  }

  function boot() {
    initDealsBoard();
    initRecordPage();
    initContactsTools();
    initOutreachV3();
    initAiQueueV3();
    initOverviewV3();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
}());
