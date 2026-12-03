/* FFM service worker — app shell only.
 * FTP sessions, downloads and API calls always go to the network. */
const VERSION = 'v1';
const SHELL_CACHE = `ffm-shell-${VERSION}`;
const RUNTIME_CACHE = `ffm-runtime-${VERSION}`;

const SHELL = [
  '/',
  '/manifest.webmanifest',
  '/style.css',
  '/app.js',
  '/lang.js',
  '/logo.png',
  '/favicon.ico',
  '/assets/icons/icon-192.png',
  '/assets/icons/icon-512.png',
  '/assets/inter/Inter.css',
  '/assets/inter/Inter-VariableFont_opsz,wght.woff2',
  '/assets/fontawesome/css/all.min.css',
  '/assets/tailwindui/tailwind.min.js'
];

/* Icons and font binaries never change in place: cache first. */
const CACHE_FIRST = /^\/assets\/(icons\/|fontawesome\/webfonts\/)/;

self.addEventListener('install', event => {
  event.waitUntil((async () => {
    const cache = await caches.open(SHELL_CACHE);
    /* One missing file must not break the whole install. */
    await Promise.allSettled(SHELL.map(url => cache.add(url)));
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    const keep = new Set([SHELL_CACHE, RUNTIME_CACHE]);
    const names = await caches.keys();
    await Promise.all(names.map(name => (keep.has(name) ? null : caches.delete(name))));
    await self.clients.claim();
  })());
});

async function networkFirst(request, cacheName, fallbackUrl) {
  const cache = await caches.open(cacheName);
  try {
    const response = await fetch(request);
    if (response && response.ok) cache.put(request, response.clone());
    return response;
  } catch (err) {
    const hit = await cache.match(request, { ignoreSearch: true });
    if (hit) return hit;
    if (fallbackUrl) {
      const fallback = await cache.match(fallbackUrl, { ignoreSearch: true });
      if (fallback) return fallback;
    }
    return new Response('Offline', {
      status: 503,
      headers: { 'Content-Type': 'text/plain; charset=utf-8' }
    });
  }
}

async function cacheFirst(request, cacheName) {
  const cache = await caches.open(cacheName);
  const hit = await cache.match(request, { ignoreSearch: true });
  if (hit) return hit;
  const response = await fetch(request);
  if (response && response.ok) cache.put(request, response.clone());
  return response;
}

self.addEventListener('fetch', event => {
  const request = event.request;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  /* Live channels and token-bearing downloads are never cached. */
  if (url.pathname === '/ws' || url.pathname.startsWith('/api/')) return;

  if (request.mode === 'navigate') {
    event.respondWith(networkFirst(request, SHELL_CACHE, '/'));
    return;
  }

  if (CACHE_FIRST.test(url.pathname)) {
    event.respondWith(cacheFirst(request, RUNTIME_CACHE));
    return;
  }

  event.respondWith(networkFirst(request, RUNTIME_CACHE));
});
