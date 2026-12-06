/* StoryZenic Digital ERP — CSP-safe declarative event actions.
 *
 * The Content-Security-Policy forbids inline event-handler attributes (script-src-attr 'none'), so templates declare
 * behaviour with data attributes instead:
 *   data-click / data-change / data-input / data-submit = "fnName(arg, ...); otherFn(...)"
 *   data-modal-open / data-modal-close = "<element id>"
 * Arguments are literals (numbers, true/false/null, 'single' or "double" quoted strings) or the tokens
 * this, event, this.value, this.checked, this.form. Functions are looked up on window (dotted paths allowed) and are never
 * evaluated from strings. Dynamic values must be serialised with |tojson (|forceescape inside double-quoted attributes).
 */
(function () {
  'use strict';

  var TOKEN_RE = /^(this|event)(\.(value|checked|form|dataset\.[A-Za-z_][\w]*))?$/;

  function readString(src, start) {
    var quote = src.charAt(start);
    var i = start + 1;
    var out = '';
    while (i < src.length) {
      var ch = src.charAt(i);
      if (ch === '\\') {
        var nx = src.charAt(i + 1);
        if (quote === '"') {
          var m = /^\\(?:u[0-9a-fA-F]{4}|.)/.exec(src.slice(i));
          try { out += JSON.parse('"' + m[0] + '"'); } catch (e) { out += nx; }
          i += m[0].length;
          continue;
        }
        out += nx;
        i += 2;
        continue;
      }
      if (ch === quote) return { value: out, end: i + 1 };
      out += ch;
      i += 1;
    }
    return null;
  }

  function parseCalls(src) {
    var calls = [];
    var i = 0;
    var n = src.length;
    function skipWs() { while (i < n && /[\s;]/.test(src.charAt(i))) i += 1; }
    skipWs();
    while (i < n) {
      var m = /^(?:return\s+)?([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*\(/.exec(src.slice(i));
      if (!m) return calls;
      var call = { name: m[1], args: [], returns: /^return\s/.test(m[0]) };
      i += m[0].length;
      for (;;) {
        while (i < n && /\s/.test(src.charAt(i))) i += 1;
        if (src.charAt(i) === ')') { i += 1; break; }
        var ch = src.charAt(i);
        if (ch === '"' || ch === "'") {
          var s = readString(src, i);
          if (!s) return calls;
          call.args.push({ k: 'lit', v: s.value });
          i = s.end;
        } else {
          var tm = /^[^,)\s]+/.exec(src.slice(i));
          if (!tm) return calls;
          var tok = tm[0];
          i += tok.length;
          if (/^-?\d+(\.\d+)?$/.test(tok)) call.args.push({ k: 'lit', v: Number(tok) });
          else if (tok === 'true') call.args.push({ k: 'lit', v: true });
          else if (tok === 'false') call.args.push({ k: 'lit', v: false });
          else if (tok === 'null') call.args.push({ k: 'lit', v: null });
          else if (TOKEN_RE.test(tok)) call.args.push({ k: 'tok', v: tok });
          else return calls;
        }
        while (i < n && /\s/.test(src.charAt(i))) i += 1;
        if (src.charAt(i) === ',') { i += 1; continue; }
        if (src.charAt(i) === ')') { i += 1; break; }
        return calls;
      }
      calls.push(call);
      skipWs();
    }
    return calls;
  }

  function resolveToken(tok, el, ev) {
    var parts = tok.split('.');
    var cur = parts[0] === 'event' ? ev : el;
    for (var j = 1; j < parts.length && cur != null; j += 1) cur = cur[parts[j]];
    return cur;
  }

  function resolveFn(name) {
    var parts = name.split('.');
    var parent = window;
    for (var j = 0; j < parts.length - 1; j += 1) {
      parent = parent && parent[parts[j]];
    }
    var fn = parent && parent[parts[parts.length - 1]];
    return typeof fn === 'function' ? { fn: fn, parent: parent } : null;
  }

  var CACHE = {};
  function callsFor(src) {
    if (!CACHE[src]) CACHE[src] = parseCalls(src);
    return CACHE[src];
  }

  function run(el, ev, src) {
    var result;
    callsFor(src).forEach(function (call) {
      var target = resolveFn(call.name);
      if (!target) {
        if (window.console) console.error('data-action: unknown function ' + call.name);
        return;
      }
      var args = call.args.map(function (a) { return a.k === 'tok' ? resolveToken(a.v, el, ev) : a.v; });
      var out = target.fn.apply(target.parent, args);
      if (call.returns) result = out;
    });
    return result;
  }

  function delegate(type, attr) {
    document.addEventListener(type, function (ev) {
      var el = ev.target && ev.target.closest ? ev.target.closest('[' + attr + ']') : null;
      if (!el) return;
      var out = run(el, ev, el.getAttribute(attr));
      if (out === false) ev.preventDefault();
    });
  }

  delegate('click', 'data-click');
  delegate('change', 'data-change');
  delegate('input', 'data-input');
  delegate('submit', 'data-submit');

  document.addEventListener('click', function (ev) {
    var t = ev.target && ev.target.closest ? ev.target.closest('[data-modal-open],[data-modal-close]') : null;
    if (!t) return;
    var id = t.getAttribute('data-modal-open') || t.getAttribute('data-modal-close');
    var modal = document.getElementById(id);
    if (modal) modal.classList.toggle('open', t.hasAttribute('data-modal-open'));
  });

  window.szParseActions = parseCalls;

  window.szSetText = function (id, value) {
    var el = document.getElementById(id);
    if (el) el.textContent = value;
  };
  window.szSubmitForm = function (el) {
    if (el && el.form) el.form.submit();
  };
  window.szSetValue = function (id, value) {
    var el = document.getElementById(id);
    if (el) el.value = value;
  };

  function activateAsyncStyles() {
    document.querySelectorAll('link[data-async-css]').forEach(function (l) { l.media = 'all'; });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', activateAsyncStyles);
  else activateAsyncStyles();
}());
