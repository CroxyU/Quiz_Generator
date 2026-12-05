/* Service worker «Шалфея»: оболочка приложения и просмотр уже загруженных колод без сети.
 *
 *  • Оболочка (страница, JS, CSS, значки) кэшируется при установке; при обновлении версии кэш пересоздаётся.
 *  • Данные колод, профиля и статистики — «сначала сеть, при её отсутствии — кэш». Ключ кэша зависит от
 *    токена пользователя, поэтому данные одного аккаунта никогда не отдаются другому.
 *  • Всё остальное (генерация, OCR, вход, отправка занятий и т. д.) идёт напрямую в сеть: офлайн-очередь
 *    занятий ведёт сама страница (app.js).
 */
const VERSION = '__V__';
const SHELL_CACHE = 'shalfey-shell-' + VERSION;
const API_CACHE = 'shalfey-api';

const SHELL_URLS = [
  '/',
  '/static/app.js?v=' + VERSION,
  '/static/app.css?v=' + VERSION,
  '/static/theme.js?v=' + VERSION,
  '/manifest.webmanifest',
  '/static/icons/icon-192.png',
];

// Эти GET-запросы можно показывать из кэша, когда сети нет. Остальное кэшировать нельзя или бессмысленно.
const CACHEABLE_API = [
  /^\/api\/me$/,
  /^\/api\/sets$/,
  /^\/api\/sets\/\d+$/,
  /^\/api\/stats$/,
  /^\/api\/review\/today$/,
];

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(SHELL_CACHE)
      .then(cache => cache.addAll(SHELL_URLS))
      .catch(() => { /* сеть пропала во время установки — приложение просто не будет офлайн-доступным */ })
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys
        .filter(key => key.startsWith('shalfey-shell-') && key !== SHELL_CACHE)
        .map(key => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('message', event => {
  if (event.data && event.data.type === 'clear-api-cache') event.waitUntil(caches.delete(API_CACHE));
});

// Короткий отпечаток токена: нужен только чтобы разделить кэш разных пользователей.
function userKey(request) {
  const auth = request.headers.get('Authorization') || '';
  let h = 5381;
  for (let i = 0; i < auth.length; i++) h = ((h << 5) + h + auth.charCodeAt(i)) | 0;
  return (h >>> 0).toString(36);
}

function apiCacheKey(request) {
  const url = new URL(request.url);
  url.searchParams.set('__u', userKey(request));
  return url.href;
}

// Сервер недоступен: сеть оборвана или прокси ответил 502/503/504 («stale-if-error» — лучше устаревшие данные, чем ничего).
const isDown = response => [502, 503, 504].includes(response.status);

async function networkFirstApi(request) {
  const key = apiCacheKey(request);
  const cache = await caches.open(API_CACHE);
  let response = null;
  try { response = await fetch(request); } catch (err) { response = null; }
  if (response && response.ok) {
    await cache.put(key, response.clone());
    return response;
  }
  if (response && !isDown(response)) return response;   // обычная ошибка (401, 404…) — показываем как есть
  const cached = await cache.match(key);
  if (cached) return cached;
  return response || new Response(JSON.stringify({ detail: 'Нет соединения с сервером' }), {
    status: 503, headers: { 'Content-Type': 'application/json', 'X-Offline': '1' },
  });
}

async function networkFirstPage(request) {
  let response = null;
  try { response = await fetch(request); } catch (err) { response = null; }
  if (response && response.ok) {
    (await caches.open(SHELL_CACHE)).put('/', response.clone());
    return response;
  }
  if (response && !isDown(response)) return response;
  return (await caches.match('/')) || response || new Response('Нет соединения', { status: 503 });
}

async function cacheFirstStatic(request) {
  const cached = await caches.match(request);
  if (cached) return cached;
  const response = await fetch(request);
  if (response.ok) (await caches.open(SHELL_CACHE)).put(request, response.clone());
  return response;
}

self.addEventListener('fetch', event => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  if (url.pathname.startsWith('/api/')) {
    if (CACHEABLE_API.some(re => re.test(url.pathname))) event.respondWith(networkFirstApi(request));
    return;
  }
  if (request.mode === 'navigate' || url.pathname === '/') {
    event.respondWith(networkFirstPage(request));
    return;
  }
  if (url.pathname.startsWith('/static/') || url.pathname === '/manifest.webmanifest') {
    // Версионированные файлы неизменны — отдаём из кэша; остальные всегда пробуем обновить.
    event.respondWith(url.searchParams.has('v') ? cacheFirstStatic(request) : fetch(request).catch(() => caches.match(request)));
  }
});
