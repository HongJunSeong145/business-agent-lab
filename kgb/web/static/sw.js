// 서비스 워커: 화면 껍데기(CSS·JS·아이콘)만 캐시한다. 업무 데이터는 항상 서버에서 받는다(오래된 할 일을 보여 주지 않기 위해).
const CACHE = "kgb-shell-v15";   // CSS·JS 를 바꾸면 올린다 (캐시를 먼저 쓰므로)
const SHELL = ["/static/style.css", "/static/app.js", "/static/icon.svg", "/static/icon-192.png"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)));
  self.skipWaiting();
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((ks) => Promise.all(ks.filter((k) => k !== CACHE).map((k) => caches.delete(k)))));
  self.clients.claim();
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method === "GET" && url.pathname.startsWith("/static/")) {
    e.respondWith(caches.match(e.request).then((r) => r || fetch(e.request)));
  }
});
