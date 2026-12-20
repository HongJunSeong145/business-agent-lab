// 서비스 워커: 화면 껍데기(CSS·JS·아이콘)만 캐시한다. 업무 데이터는 항상 서버에서 받는다(오래된 할 일을 보여 주지 않기 위해).
const CACHE = "kgb-shell-v21";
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
    // 네트워크 먼저(배포된 새 CSS·JS), 끊겼을 때만 캐시. 캐시를 먼저 쓰면 옛 app.js 가 남아 버튼 값이 빠진 일이 있었다(12-20)
    e.respondWith(fetch(e.request).then((r) => {
      if (r.ok) { const c = r.clone(); caches.open(CACHE).then((k) => k.put(e.request, c)); }
      return r;
    }).catch(() => caches.match(e.request, { ignoreSearch: true })));
  }
});
