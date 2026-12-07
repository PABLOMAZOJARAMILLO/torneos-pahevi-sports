const CACHE_VERSION = 'pahevi-offline-v2';
const PRECACHE = ['/manifest.webmanifest',
  '/static/torneos/img/icono-192.png', '/static/torneos/img/icono-512.png'];
const OFFLINE_HTML = '<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Sin conexión</title><style>body{font-family:Arial;background:#07111f;color:white;padding:32px}h1{color:#00ff66}a{color:#00ff66}</style><h1>Sin conexión</h1><p>No cambiamos de torneo. Abre un partido que ya hayas visitado para registrar datos pendientes y vuelve a intentarlo cuando regrese la señal.</p><p><a href="/planillero/partidos/">Mis partidos guardados</a></p></html>';

function paginaOffline() {
  return new Response(OFFLINE_HTML, {headers: {'Content-Type': 'text/html; charset=utf-8'}});
}

function paginaDelPlanillero(pathname) {
  return pathname === '/planillero/partidos/' || /^\/partido\/\d+\/editor-movil\/$/.test(pathname);
}

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE_VERSION)
    .then((cache) => Promise.allSettled(PRECACHE.map((url) => cache.add(url))))
    .then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((key) => key !== CACHE_VERSION).map((key) => caches.delete(key))))
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  if (request.mode === 'navigate') {
    const llave = new Request(url.origin + url.pathname);
    event.respondWith(fetch(request).then((response) => {
      if (response.ok && paginaDelPlanillero(url.pathname)) {
        event.waitUntil(caches.open(CACHE_VERSION).then((cache) => cache.put(llave, response.clone())));
      }
      return response;
    }).catch(async () => {
      if (paginaDelPlanillero(url.pathname)) {
        return (await caches.match(llave)) || paginaOffline();
      }
      return paginaOffline();
    }));
    return;
  }

  if (url.pathname.startsWith('/static/')) {
    event.respondWith(caches.match(request).then((cached) => cached || fetch(request).then((response) => {
      if (response.ok) caches.open(CACHE_VERSION).then((cache) => cache.put(request, response.clone()));
      return response;
    })));
  }
});
