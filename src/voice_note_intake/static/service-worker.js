importScripts("./push-target.js");

const CACHE = "capture-shell-v14";
const SHELL = [
  "./",
  "./app.css",
  "./app.js",
  "./outbox.js",
  "./proposals.js",
  "./ui.js",
  "./push-target.js",
  "./capture-icon.svg",
  "./manifest.webmanifest",
  "./capture-settings.json",
];
// Skip the HTTP cache, or a new version could store the previous release's files.
const fresh = path => new Request(path, { cache: "reload" });

self.addEventListener("install", event => {
  event.waitUntil(caches.open(CACHE)
    .then(cache => cache.addAll(SHELL.map(fresh)))
    .then(() => self.skipWaiting()));
});

self.addEventListener("activate", event => {
  event.waitUntil(
    caches.keys().then(keys => Promise.all(keys.filter(key => key !== CACHE).map(key => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", event => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin || url.pathname.startsWith("/v1/")) return;
  if (url.pathname.endsWith("/capture-settings.json")) {
    event.respondWith(fetch(request).then(response => {
      if (response.ok) caches.open(CACHE).then(cache => cache.put(request, response.clone()));
      return response;
    }).catch(() => caches.match(request)));
    return;
  }
  // One page serves every screen, so all of them open offline.
  if (request.mode === "navigate" && /^\/(history|proposals(\/.*)?)?$/.test(url.pathname)) {
    event.respondWith(caches.match("./").then(cached => cached || fetch(request)));
    return;
  }
  event.respondWith(caches.match(request).then(cached => cached || fetch(request).then(response => {
    if (response.ok) caches.open(CACHE).then(cache => cache.put(request, response.clone()));
    return response;
  })));
});

function pushPayload(event) {
  try {
    const payload = event.data ? event.data.json() : {};
    return payload && typeof payload === "object" ? payload : {};
  } catch (_error) {
    return {};
  }
}

// Resolve against the app, and keep to its own origin.
function appUrl(path) {
  try {
    const url = new URL(path || "./", self.registration.scope);
    if (url.origin === self.location.origin) return url.href;
  } catch (_error) {
    // Fall through to the start page.
  }
  return new URL("./", self.registration.scope).href;
}

// Recording the target must never delay or block the notification.
const RECORD_TIMEOUT_MS = 1000;

self.addEventListener("push", event => {
  const payload = pushPayload(event);
  const url = appUrl(payload.url);
  const options = { body: String(payload.body || ""), data: { url } };
  if (payload.tag) options.tag = String(payload.tag);
  // Start showing synchronously: WebKit expects a notification for every push, promptly.
  const shown = self.registration.showNotification(String(payload.title || "Capture"), options);
  // If the tap never reaches notificationclick, the app still finds the target.
  const recorded = Promise.race([
    PushTarget.record(url),
    new Promise(resolve => setTimeout(resolve, RECORD_TIMEOUT_MS)),
  ]).catch(() => {});
  event.waitUntil(Promise.all([shown, recorded]));
});

self.addEventListener("notificationclick", event => {
  event.notification.close();
  const url = appUrl(event.notification.data?.url);
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    let client = windows.find(item => item.visibilityState === "visible") || windows[0] || null;
    if (client) {
      // Focus first: it needs the click's activation, which navigation may consume.
      client = await client.focus().catch(() => client);
      try {
        if (client.url !== url) client = (await client.navigate(url)) || client;
      } catch (_error) {
        client = null;
      }
    }
    if (!client) client = await self.clients.openWindow(url).catch(() => null);
    if (client) await PushTarget.clear(url).catch(() => {});
  })());
});
