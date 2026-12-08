/* StoryZenic ERP v2.0 — Hand-written SVG Gantt Renderer (max 300 bars, shaded Fridays/holidays, dependency arrows, cascade preview) */
(function () {
  var MAX_BARS = 300;
  var ROW_H = 34;
  var HEADER_H = 44;
  var LABEL_W = 230;
  var DAY_W = 28;

  function parseDay(str) {
    if (!str) return null;
    var s = String(str).slice(0, 10);
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
    if (!m) return null;
    return new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
  }

  function isoDay(dt) {
    return dt.toISOString().slice(0, 10);
  }

  function addDays(dt, n) {
    return new Date(dt.getTime() + n * 86400000);
  }

  function diffDays(a, b) {
    return Math.round((a.getTime() - b.getTime()) / 86400000);
  }

  function svgEl(tag, attrs, text) {
    var el = document.createElementNS('http://www.w3.org/2000/svg', tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        el.setAttribute(k, String(attrs[k]));
      });
    }
    if (text != null) el.textContent = String(text);
    return el;
  }

  window.szRenderGantt = function (container, opts) {
    if (!container) return;
    opts = opts || {};
    var items = (opts.items || []).slice(0, MAX_BARS);
    var deps = opts.dependencies || [];
    var holidaySet = new Set((opts.holidays || []).map(function (d) { return String(d).slice(0, 10); }));

    container.innerHTML = '';
    if (!items.length) {
      container.innerHTML = '<div class="sz-empty">No dated deliverables or tasks to plot on Gantt.</div>';
      return;
    }

    var minD = null;
    var maxD = null;
    var today = parseDay(new Date().toISOString());

    var normalized = items.map(function (it, idx) {
      var endDt = parseDay(it.due_on || it.due_at || it.due_date) || addDays(today, 3);
      var startDt = parseDay(it.start_on || it.start_at || it.start_date || it.footage_received_at) || addDays(endDt, -2);
      if (startDt > endDt) startDt = endDt;
      if (!minD || startDt < minD) minD = startDt;
      if (!maxD || endDt > maxD) maxD = endDt;
      return { raw: it, idx: idx, start: startDt, end: endDt };
    });

    minD = addDays(minD, -2);
    maxD = addDays(maxD, 7);
    var totalDays = Math.max(14, Math.min(120, diffDays(maxD, minD) + 1));

    var svgW = LABEL_W + totalDays * DAY_W;
    var svgH = HEADER_H + normalized.length * ROW_H + 16;

    var wrap = document.createElement('div');
    wrap.style.overflowX = 'auto';
    wrap.style.border = '1px solid var(--border-subtle)';
    wrap.style.borderRadius = '10px';
    wrap.style.background = 'var(--bg-canvas)';

    var svg = svgEl('svg', { width: svgW, height: svgH, role: 'img', 'aria-label': 'Production Gantt schedule' });
    svg.style.display = 'block';
    svg.style.fontFamily = 'var(--font-mono, monospace)';

    var defs = svgEl('defs');
    var marker = svgEl('marker', { id: 'sz-arrow', markerWidth: '6', markerHeight: '6', refX: '5', refY: '3', orient: 'auto' });
    marker.appendChild(svgEl('path', { d: 'M0,0 L6,3 L0,6 Z', fill: 'var(--text-muted, #8892a0)' }));
    defs.appendChild(marker);
    svg.appendChild(defs);

    // Day columns (shade Fridays + holidays)
    for (var d = 0; d < totalDays; d++) {
      var curDt = addDays(minD, d);
      var iso = isoDay(curDt);
      var isFriday = curDt.getUTCDay() === 5;
      var isHoliday = holidaySet.has(iso);
      var x = LABEL_W + d * DAY_W;

      if (isFriday || isHoliday) {
        svg.appendChild(svgEl('rect', {
          x: x, y: HEADER_H, width: DAY_W, height: normalized.length * ROW_H,
          fill: isHoliday ? 'rgba(248, 113, 113, 0.10)' : 'rgba(255, 243, 62, 0.06)'
        }));
      }
      svg.appendChild(svgEl('line', {
        x1: x, y1: HEADER_H, x2: x, y2: svgH,
        stroke: 'rgba(255,255,255,0.06)', 'stroke-width': '1'
      }));
      if (d % 2 === 0 || curDt.getUTCDate() === 1) {
        svg.appendChild(svgEl('text', {
          x: x + 4, y: 26, fill: isFriday ? 'var(--brand-yellow, #fff33e)' : '#9ca3af', 'font-size': '10'
        }, iso.slice(5)));
      }
    }

    var rowByKey = {};
    normalized.forEach(function (n) {
      var r = n.raw;
      var kind = r.kind || 'deliverable';
      var key = kind + ':' + r.id;
      var y = HEADER_H + n.idx * ROW_H;

      svg.appendChild(svgEl('line', {
        x1: 0, y1: y + ROW_H, x2: svgW, y2: y + ROW_H,
        stroke: 'rgba(255,255,255,0.05)', 'stroke-width': '1'
      }));

      var label = String(r.title || (kind + ' #' + r.id)).slice(0, 26);
      svg.appendChild(svgEl('text', {
        x: 10, y: y + 21, fill: '#e5e7eb', 'font-size': '11.5'
      }, label));

      var sOff = Math.max(0, diffDays(n.start, minD));
      var eOff = Math.max(sOff, diffDays(n.end, minD));
      var bx = LABEL_W + sOff * DAY_W + 2;
      var bw = Math.max(14, (eOff - sOff + 1) * DAY_W - 4);
      var by = y + 7;
      var bh = 20;

      rowByKey[key] = { x: bx, xEnd: bx + bw, cy: by + bh / 2, raw: r };

      if (r.is_milestone) {
        var cx = LABEL_W + eOff * DAY_W + DAY_W / 2;
        var cy = by + bh / 2;
        var dia = svgEl('polygon', {
          points: cx + ',' + (cy - 9) + ' ' + (cx + 9) + ',' + cy + ' ' + cx + ',' + (cy + 9) + ' ' + (cx - 9) + ',' + cy,
          fill: 'var(--brand-yellow, #fff33e)',
          style: 'cursor:pointer;'
        });
        dia.addEventListener('click', function () {
          if (opts.onRescheduleRequest) opts.onRescheduleRequest(r, isoDay(addDays(n.end, 1)));
        });
        svg.appendChild(dia);
      } else {
        var color = r.sla_status === 'overdue' ? '#ef4444' : (r.sla_status === 'at_risk' ? '#f59e0b' : '#3b82f6');
        var g = svgEl('g', { style: 'cursor:grab;' });
        var rect = svgEl('rect', { x: bx, y: by, width: bw, height: bh, rx: 4, fill: color, opacity: '0.88', 'data-kind': kind, 'data-id': r.id });
        g.appendChild(rect);
        g.appendChild(svgEl('text', { x: bx + 6, y: by + 13.5, fill: '#fff', 'font-size': '10' }, (r.stage || r.status || '').slice(0, 12)));

        // Drag horizontally or click +1 day button via reschedule prompt
        var dragStartX = null;
        g.addEventListener('mousedown', function (ev) {
          dragStartX = ev.clientX;
        });
        g.addEventListener('mouseup', function (ev) {
          if (dragStartX == null) return;
          var deltaPx = ev.clientX - dragStartX;
          dragStartX = null;
          var deltaDays = Math.round(deltaPx / DAY_W);
          if (deltaDays === 0) return;
          var proposed = addDays(n.end, deltaDays);
          if (opts.onRescheduleRequest) opts.onRescheduleRequest(r, isoDay(proposed));
        });
        g.addEventListener('dblclick', function () {
          var nextDay = prompt('Reschedule "' + (r.title || '') + '" due date (YYYY-MM-DD):', isoDay(n.end));
          if (nextDay && opts.onRescheduleRequest) opts.onRescheduleRequest(r, nextDay);
        });
        svg.appendChild(g);
      }
    });

    // Dependency arrows
    deps.forEach(function (dep) {
      var aKey = (dep.blocker_kind || dep.predecessor_type) + ':' + (dep.blocker_id || dep.predecessor_id);
      var bKey = (dep.blocked_kind || dep.successor_type) + ':' + (dep.blocked_id || dep.successor_id);
      var a = rowByKey[aKey];
      var b = rowByKey[bKey];
      if (!a || !b) return;
      var pathD = 'M' + a.xEnd + ',' + a.cy + ' C' + (a.xEnd + 16) + ',' + a.cy + ' ' + (b.x - 16) + ',' + b.cy + ' ' + (b.x - 2) + ',' + b.cy;
      svg.appendChild(svgEl('path', {
        d: pathD, fill: 'none', stroke: '#9ca3af', 'stroke-width': '1.4', 'marker-end': 'url(#sz-arrow)'
      }));
    });

    wrap.appendChild(svg);
    container.appendChild(wrap);
  };
})();
