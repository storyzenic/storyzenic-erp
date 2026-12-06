/* StoryZenic public site: reveal animation, live-preview sync and contact form (no inline script, so /site HTML can be cached). */
(function () {
  var obs = ('IntersectionObserver' in window) ? new IntersectionObserver(function (entries) {
    entries.forEach(function (e) { if (e.isIntersecting) e.target.classList.add('in'); });
  }, { threshold: 0.08 }) : null;
  document.querySelectorAll('.sz-reveal').forEach(function (el) {
    if (obs) obs.observe(el); else el.classList.add('in');
  });

  window.addEventListener('message', function (ev) {
    if (ev.origin !== window.location.origin) return;
    if (!ev.data || ev.data.type !== 'sz_canvas_sync') return;
    var st = ev.data.state || {};
    var r = document.documentElement;
    r.setAttribute('data-theme', st.default_theme || 'dark');
    if (st.style_json) {
      r.style.setProperty('--site-bg', st.style_json.bg_canvas);
      r.style.setProperty('--site-surface', st.style_json.bg_surface);
      r.style.setProperty('--site-yellow', st.style_json.accent_yellow);
      r.style.setProperty('--site-radius', st.style_json.radius_px + 'px');
      r.style.setProperty('--site-scale', st.style_json.type_scale);
      r.style.setProperty('--site-blur', st.style_json.glass_blur_px + 'px');
    }
    if (st.animation_json) {
      r.style.setProperty('--anim-dur', st.animation_json.duration_ms + 'ms');
      r.style.setProperty('--anim-del', st.animation_json.delay_ms + 'ms');
      r.style.setProperty('--anim-ease', st.animation_json.easing);
      r.style.setProperty('--glow-alpha', st.animation_json.glow_intensity);
      r.style.setProperty('--grad-angle', st.animation_json.gradient_angle + 'deg');
      document.querySelectorAll('.sz-reveal').forEach(function (el) {
        el.setAttribute('data-preset', st.animation_json.reveal_preset);
        el.classList.add('in');
      });
    }
    var eb = document.getElementById('hero-eyebrow'); if (eb && st.hero_eyebrow) eb.textContent = st.hero_eyebrow;
    var hl = document.getElementById('hero-headline'); if (hl && st.hero_headline) hl.textContent = st.hero_headline;
    var hs = document.getElementById('hero-sub'); if (hs && st.hero_subheadline !== undefined) hs.textContent = st.hero_subheadline;
    var container = document.getElementById('site-sections');
    if (container && Array.isArray(st.sections_json)) {
      st.sections_json.forEach(function (s) {
        var node = container.querySelector('[data-sec="' + s.id + '"]');
        if (!node) return;
        node.style.display = s.enabled ? '' : 'none';
        container.appendChild(node);
      });
    }
  });

  var form = document.getElementById('site-contact-form');
  if (form) {
    form.onsubmit = function (e) {
      e.preventDefault();
      var body = {};
      new FormData(form).forEach(function (v, k) { body[k] = v; });
      fetch('/api/public/v1/website/contact', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      }).then(function (r) { return r.json(); }).then(function (d) {
        var msg = document.getElementById('site-contact-msg');
        if (d.ok) { form.reset(); msg.style.color = 'var(--site-yellow)'; msg.textContent = 'Inquiry received. Our producer team will reply shortly.'; }
        else { msg.style.color = '#f87171'; msg.textContent = d.error || 'Please check your input.'; }
      });
    };
  }
})();
