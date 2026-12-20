/* Minimal service worker: app-shell cache so the dashboard installs and opens offline.
 * Live data is never cached — it comes over MQTT; retained values give last-known on reconnect. */
var CACHE = "iot-core-v2";
var SHELL = ["./index.html", "./app.js", "./style.css", "./manifest.webmanifest", "./icon.svg", "./vendor/mqtt.min.js"];

self.addEventListener("install", function (e) {
  // Take over as soon as a new worker is installed rather than waiting for every tab
  // holding the old one to close, which on a dashboard left open all day is never.
  self.skipWaiting();
  e.waitUntil(caches.open(CACHE).then(function (c) { return c.addAll(SHELL); }));
});
self.addEventListener("activate", function (e) {
  e.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) { return k !== CACHE; }).map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});
self.addEventListener("notificationclick", function (e) {
  e.notification.close();
  e.waitUntil(clients.matchAll({ type: "window" }).then(function (list) {
    if (list.length) return list[0].focus();
    return clients.openWindow("./index.html");
  }));
});
self.addEventListener("fetch", function (e) {
  if (e.request.method !== "GET") return;
  var url = e.request.url;

  // The spec and the manifest are per-deployment and access-controlled: always network
  // first, falling back to cache only when offline.
  if (url.indexOf("dashboard.json") !== -1 || url.indexOf("manifest.webmanifest") !== -1) {
    e.respondWith(fetch(e.request).catch(function () { return caches.match(e.request); }));
    return;
  }

  // App shell: stale-while-revalidate.
  //
  // Cache-FIRST alone pinned the shell permanently. CACHE is a hardcoded name, so a browser
  // that had ever opened a dashboard at this origin kept serving the app.js it cached the
  // first time: a rebuilt dashboard reached nobody, and the only cure was clearing site
  // data. Serving the cached copy AND refreshing it in the background keeps both the
  // instant open and the offline guarantee, and a deploy lands on the next load.
  e.respondWith(caches.match(e.request).then(function (cached) {
    var network = fetch(e.request).then(function (res) {
      if (res && res.ok && res.type === "basic") {
        var copy = res.clone();
        caches.open(CACHE).then(function (c) { c.put(e.request, copy); });
      }
      return res;
    }).catch(function () { return cached; });
    return cached || network;
  }));
});
