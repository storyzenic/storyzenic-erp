/* StoryZenic Digital ERP — Static-Shell Service Worker (Phase 6 PWA)
 *
 * Security & privacy contract:
 * - Caches ONLY static shell assets under /static/ (CSS, JS, fonts, icons, manifest).
 * - NEVER caches /api/ paths, non-GET requests (POST/PATCH/PUT/DELETE),
 *   or authenticated HTML pages containing personal or financial data.
 */
'use strict';

var CACHE_VERSION = 'sz-static-shell-v2';
var PRECACHE_ASSETS = [
  '/static/css/brand.css',
  '/static/css/v3-mobile.css',
  '/static/js/brand.js',
  '/static/js/csp-actions.js',
  '/static/js/v3-mobile.js',
  '/static/brand/favicon.svg',
  '/static/brand/story-zenic-logo.svg',
  '/static/fonts/inter/InterVariable-latin.woff2',
  '/static/manifest.webmanifest'
];

var STATIC_EXT_RE = /\.(?:css|js|woff2?|ttf|svg|png|jpe?g|webp|ico|webmanifest)$/i;

function isStaticShellAsset(url) {
  if (!url || url.origin !== self.location.origin) return false;
  var p = url.pathname;
  if (p === '/sw.js' || p === '/static/sw.js') return false;
  if (p.indexOf('/api/') !== -1 || p.indexOf('/api') === 0) return false;
  if (p.indexOf('/static/') !== 0) return false;
  return STATIC_EXT_RE.test(p);
}

function isNetworkOnlyRequest(request, url) {
  if (!request || request.method !== 'GET') return true;
  if (!url || url.origin !== self.location.origin) return true;
  if (url.pathname.indexOf('/api/') !== -1 || url.pathname === '/api') return true;
  if (request.mode === 'navigate' || request.destination === 'document') return true;
  var accept = (request.headers && request.headers.get('accept')) || '';
  if (accept.indexOf('text/html') !== -1) return true;
  return !isStaticShellAsset(url);
}

/* Store a fresh asset and drop older versions of the same file (other ?v= values), so the cache does not grow. */
function storeAsset(cache, req, resp) {
  return cache.put(req, resp).then(function () {
    return cache.keys();
  }).then(function (keys) {
    var path = new URL(req.url).pathname;
    return Promise.all(keys.filter(function (k) {
      return k.url !== req.url && new URL(k.url).pathname === path;
    }).map(function (k) { return cache.delete(k); }));
  }).catch(function () { return null; });
}

self.addEventListener('install', function (event) {
  event.waitUntil(
    caches.open(CACHE_VERSION).then(function (cache) {
      return Promise.allSettled(
        PRECACHE_ASSETS.map(function (assetUrl) {
          return fetch(assetUrl, { credentials: 'same-origin' }).then(function (resp) {
            if (resp && resp.ok) {
              var ct = (resp.headers.get('content-type') || '').toLowerCase();
              if (ct.indexOf('text/html') === -1) {
                return cache.put(assetUrl, resp);
              }
            }
            return null;
          }).catch(function () { return null; });
        })
      );
    }).then(function () {
      return self.skipWaiting();
    })
  );
});

self.addEventListener('activate', function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(
        keys.filter(function (k) {
          return k.indexOf('sz-static-shell-') === 0 && k !== CACHE_VERSION;
        }).map(function (k) {
          return caches.delete(k);
        })
      );
    }).then(function () {
      return self.clients.claim();
    })
  );
});

self.addEventListener('fetch', function (event) {
  var req = event.request;
  var url;
  try {
    url = new URL(req.url);
  } catch (e) {
    return;
  }

  // Network-only bypass for all API calls, mutations, cross-origin, and HTML pages.
  if (isNetworkOnlyRequest(req, url)) {
    return;
  }

  event.respondWith(
    caches.open(CACHE_VERSION).then(function (cache) {
      return cache.match(req).then(function (cached) {
        var networkFetch = fetch(req).then(function (resp) {
          if (resp && resp.ok && resp.type === 'basic') {
            var ct = (resp.headers.get('content-type') || '').toLowerCase();
            if (ct.indexOf('text/html') === -1) {
              storeAsset(cache, req, resp.clone());
            }
          }
          return resp;
        });
        if (cached) {
          networkFetch.catch(function () {});
          return cached;
        }
        return networkFetch;
      });
    })
  );
});
