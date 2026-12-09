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

  function buildCalendlyUrl(baseUrl, name, email) {
    if (!baseUrl || String(baseUrl).indexOf('https://') !== 0) return '';
    try {
      var target = new URL(baseUrl);
      var pageParams = new URLSearchParams(window.location.search || '');
      ['utm_source', 'utm_medium', 'utm_campaign', 'utm_content', 'utm_term'].forEach(function (key) {
        var val = pageParams.get(key);
        if (val) target.searchParams.set(key, val);
      });
      if (name) target.searchParams.set('name', name);
      if (email) target.searchParams.set('email', email);
      return target.toString();
    } catch (err) {
      return '';
    }
  }

  function refreshCalendlyCtas() {
    var nameIn = document.getElementById('site-contact-name');
    var emailIn = document.getElementById('site-contact-email');
    var nameVal = nameIn ? nameIn.value.trim() : '';
    var emailVal = emailIn ? emailIn.value.trim() : '';
    document.querySelectorAll('[data-calendly-cta]').forEach(function (link) {
      var base = link.getAttribute('data-calendly-base') || '';
      var built = buildCalendlyUrl(base, nameVal, emailVal);
      if (built) link.setAttribute('href', built);
    });
  }

  refreshCalendlyCtas();
  var nameField = document.getElementById('site-contact-name');
  var emailField = document.getElementById('site-contact-email');
  if (nameField) nameField.addEventListener('input', refreshCalendlyCtas);
  if (emailField) emailField.addEventListener('input', refreshCalendlyCtas);

  var form = document.getElementById('site-contact-form');
  if (form) {
    form.onsubmit = function (e) {
      e.preventDefault();
      var body = {};
      new FormData(form).forEach(function (v, k) { body[k] = v; });
      var submittedName = (body.name || '').trim();
      var submittedEmail = (body.email || '').trim();
      var pageParams = new URLSearchParams(window.location.search || '');
      ['utm_source', 'utm_medium', 'utm_campaign', 'utm_content', 'utm_term'].forEach(function (key) {
        var val = pageParams.get(key);
        if (val && !body[key]) body[key] = val;
      });
      fetch('/api/public/v1/website/contact', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      }).then(function (r) { return r.json(); }).then(function (d) {
        var msg = document.getElementById('site-contact-msg');
        var calBox = document.getElementById('site-contact-calendly');
        if (d.ok) {
          form.reset();
          msg.style.color = 'var(--site-yellow)';
          msg.textContent = 'Inquiry received. Our producer team will reply shortly.';
          if (calBox) {
            calBox.textContent = '';
            var calBase = d.calendly_url || calBox.getAttribute('data-calendly-base') || '';
            var bookUrl = buildCalendlyUrl(calBase, submittedName, submittedEmail);
            if (bookUrl) {
              var bookLink = document.createElement('a');
              bookLink.href = bookUrl;
              bookLink.target = '_blank';
              bookLink.rel = 'noopener noreferrer';
              bookLink.className = 'btn-primary';
              bookLink.style.display = 'inline-block';
              bookLink.textContent = 'Book a call now';
              calBox.appendChild(bookLink);
            }
          }
        } else {
          msg.style.color = '#f87171';
          msg.textContent = d.error || 'Please check your input.';
        }
      });
    };
  }
})();
