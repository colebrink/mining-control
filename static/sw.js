// Mining Control service worker — minimal, network-first for everything.
// It never caches /api/ (live data must never be stale) and never touches non-GET requests.
// Static files are cached only after a successful network response, purely as an offline
// fallback for the shell when the control server is down.
// Note: browsers only register a service worker on a secure context (https or localhost), so over
// plain http on the LAN this file is simply never used — the page works without it.
const CACHE = 'mc-shell-v1';

self.addEventListener('install', () => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)));
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  let url;
  try { url = new URL(req.url); } catch { return; }
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api/')) return;           // always straight to the network, never cached
  event.respondWith((async () => {
    try {
      const res = await fetch(req, { cache: 'no-store' });
      if (res && res.ok && res.type === 'basic') {
        try {
          const cache = await caches.open(CACHE);
          await cache.put(req, res.clone());
        } catch { /* quota or private mode: ignore */ }
      }
      return res;
    } catch (err) {
      const cached = await caches.match(req, { ignoreSearch: url.pathname === '/' });
      if (cached) return cached;
      throw err;
    }
  })());
});
