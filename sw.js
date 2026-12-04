// The phone's web app, offline: the app's own files and Pyodide are kept after the first visit, and a book's
// files (podcasts, videos, chapter PDFs, pictures) are served straight from the library in IndexedDB, where
// web/bridge.js keeps it (Pyodide's IDBFS: database "/nl", store "FILE_DATA", one record per file path), with byte
// ranges so audio and video can seek.
"use strict";

const VERSION = "2a6a43bf32e48f9b";  // web/build.py writes the build's fingerprint here
const SHELL = `neuralloop-shell-${VERSION}`;
const RUNTIME = "neuralloop-runtime";  // Pyodide, pdf.js, Google's sign-in script: by URL, versioned in the URL
const SCOPE = new URL(self.registration.scope);
const ID = /^[a-z0-9-]{1,80}$/;
const TYPES = { m4a: "audio/mp4", mp3: "audio/mpeg", wav: "audio/wav", mp4: "video/mp4", webm: "video/webm", pdf: "application/pdf",
  png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", webp: "image/webp", svg: "image/svg+xml",
  json: "application/json", md: "text/markdown; charset=utf-8", txt: "text/plain; charset=utf-8", vtt: "text/vtt" };

// A new build's files are fetched past the browser's HTTP cache (GitHub Pages lets it keep files for ten minutes),
// or the new version would be stored with the old files in it.
self.addEventListener("install", event => {
  event.waitUntil(fetch(new URL("files.json", SCOPE), { cache: "no-store" }).then(r => r.json())
    .then(files => caches.open(SHELL).then(cache => cache.addAll(files.map(f => new Request(new URL(f, SCOPE), { cache: "reload" })))))
    .then(() => self.skipWaiting()));
});

self.addEventListener("activate", event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k.startsWith("neuralloop-shell-") && k !== SHELL).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", event => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET") return;
  if (url.origin === SCOPE.origin && url.pathname.startsWith(SCOPE.pathname + "book/")) {
    event.respondWith(bookFile(url.pathname.slice(SCOPE.pathname.length + 5), event.request.headers.get("range")));
    return;
  }
  if (url.origin === SCOPE.origin && url.pathname.startsWith(SCOPE.pathname + "fake-drive/")) return;  // development
  if (url.origin === SCOPE.origin && url.pathname.startsWith(SCOPE.pathname)) {
    event.respondWith(caches.match(event.request, { ignoreSearch: true }).then(hit => hit || kept(event.request)));
    return;
  }
  if (url.hostname === "cdn.jsdelivr.net") event.respondWith(kept(event.request));
});

// Fetched once, then kept (Pyodide and pdf.js are pinned by version in their address).
async function kept(request) {
  const cache = await caches.open(RUNTIME);
  const hit = await cache.match(request);
  if (hit) return hit;
  const response = await fetch(request);
  if (response.ok && response.type !== "opaque") cache.put(request, response.clone());
  return response;
}

// A book's file: "book/<id>/<path inside the book>", never a private file (".…") or anything outside the book.
async function bookFile(rest, range) {
  const [id, ...parts] = rest.split("/").map(decodeURIComponent);
  if (!ID.test(id) || !parts.length || parts.some(p => !p || p.startsWith(".") || p.includes("\\") || p === ".."))
    return new Response("", { status: 404 });
  const data = await readFile(`/nl/books/${id}/${parts.join("/")}`);
  if (!data) return new Response("", { status: 404 });
  const type = TYPES[parts[parts.length - 1].split(".").pop().toLowerCase()] || "application/octet-stream";
  const size = data.byteLength;
  const m = range && /^bytes=(\d*)-(\d*)$/.exec(range.trim());
  if (m && (m[1] || m[2])) {
    let start = m[1] ? Number(m[1]) : Math.max(0, size - Number(m[2]));
    let end = m[1] && m[2] ? Math.min(Number(m[2]), size - 1) : size - 1;
    if (start >= size || start > end) return new Response("", { status: 416, headers: { "Content-Range": `bytes */${size}` } });
    return new Response(data.slice(start, end + 1), { status: 206, headers: {
      "Content-Type": type, "Content-Length": String(end - start + 1), "Content-Range": `bytes ${start}-${end}/${size}`, "Accept-Ranges": "bytes" } });
  }
  return new Response(data, { status: 200, headers: { "Content-Type": type, "Content-Length": String(size), "Accept-Ranges": "bytes" } });
}

function readFile(path) {
  return new Promise(resolve => {
    const open = indexedDB.open("/nl");
    open.onerror = () => resolve(null);
    open.onsuccess = () => {
      const db = open.result;
      if (!db.objectStoreNames.contains("FILE_DATA")) { db.close(); return resolve(null); }
      const get = db.transaction("FILE_DATA", "readonly").objectStore("FILE_DATA").get(path);
      get.onsuccess = () => { db.close(); resolve(get.result && get.result.contents ? get.result.contents : null); };
      get.onerror = () => { db.close(); resolve(null); };
    };
  });
}
