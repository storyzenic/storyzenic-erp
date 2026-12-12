/* Runs static/sw.js with an in-memory cache and prints the cached URLs after two versions of one file were fetched. */
'use strict';
const fs = require('fs');
const vm = require('vm');
const handlers = {};
const store = new Map();
const cache = {
  match: (req) => Promise.resolve(store.get(req.url)),
  put: (req, resp) => { store.set(req.url, resp); return Promise.resolve(); },
  keys: () => Promise.resolve([...store.keys()].map((url) => ({ url }))),
  delete: (req) => Promise.resolve(store.delete(req.url))
};
const origin = 'https://erp.test';
const resp = { ok: true, type: 'basic', headers: { get: () => 'text/css' }, clone: () => resp };
vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), {
  self: { location: { origin }, addEventListener: (name, fn) => { handlers[name] = fn; } },
  caches: { open: () => Promise.resolve(cache) },
  fetch: () => Promise.resolve(resp),
  URL, Promise
});
(async () => {
  for (const path of ['/static/css/brand.css?v=1', '/static/css/v3-mobile.css?v=1', '/static/css/brand.css?v=2']) {
    const request = { url: origin + path, method: 'GET', mode: 'no-cors', destination: 'style', headers: { get: () => '*/*' } };
    let answer;
    handlers.fetch({ request, respondWith: (p) => { answer = p; } });
    await answer;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  console.log(JSON.stringify([...store.keys()].map((u) => u.slice(origin.length)).sort()));
})();
