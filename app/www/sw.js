// Service Worker: تخزين واجهة التطبيق + استقبال إشعارات FCM في الخلفية (نسخة الويب)
const CACHE = "gridpilot-v1";
const SHELL = ["./", "./index.html", "./manifest.json", "./firebase-config.js", "./icons/icon-192.png", "./icons/icon-512.png"];
self.addEventListener("install", e => { e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL))); self.skipWaiting(); });
self.addEventListener("activate", e => { e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k))))); self.clients.claim(); });
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return; // Firebase والشبكة مباشرة
  e.respondWith(fetch(e.request).then(r => { const c = r.clone(); caches.open(CACHE).then(x => x.put(e.request, c)); return r; })
    .catch(() => caches.match(e.request)));
});
// إشعارات الخلفية
try {
  importScripts("firebase-config.js",
    "https://www.gstatic.com/firebasejs/10.12.2/firebase-app-compat.js",
    "https://www.gstatic.com/firebasejs/10.12.2/firebase-messaging-compat.js");
  if (self.FIREBASE_CONFIG && !String(self.FIREBASE_CONFIG.apiKey).startsWith("YOUR")) {
    firebase.initializeApp(self.FIREBASE_CONFIG);
    firebase.messaging(); // يعرض الإشعارات تلقائياً عند وصولها والتطبيق مغلق
  }
} catch (e) {}
self.addEventListener("notificationclick", e => { e.notification.close(); e.waitUntil(clients.openWindow("./index.html")); });
