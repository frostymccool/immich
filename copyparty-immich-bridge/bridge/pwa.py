"""The bridge as an installable web app (PWA): manifest, icons and a service worker.

Installing (Chrome/Edge on desktop, Chrome on Android) gives the bridge page its own window and icon. When browser
uploads are on, the manifest also offers a shortcut to the upload page and registers an Android share target:
Share -> Immich Bridge sends the chosen files to the upload page. The service worker handles ONLY that share POST;
every other request goes to the network untouched (nothing is cached, so the page is never stale).
"""

from __future__ import annotations

import json
import os

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
ICONS = {"/icons/icon-192.png", "/icons/icon-512.png", "/icons/icon-maskable-512.png", "/icons/apple-touch-icon.png",
         "/icons/icon.svg"}

SERVICE_WORKER = """// Immich Bridge service worker: only the Android share target (Share -> Immich Bridge -> the upload page).
// Every other request is left to the network: nothing is cached.
'use strict';
var pending = null;
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });
self.addEventListener('fetch', function (e) {
  var u = new URL(e.request.url);
  if (e.request.method !== 'POST' || u.pathname !== '/upload/share') { return; }
  e.respondWith(e.request.formData().then(function (fd) {
    pending = fd.getAll('files').filter(function (f) { return f && typeof f.size === 'number'; });
    return Response.redirect('/upload?share=1', 303);
  }).catch(function () { return Response.redirect('/upload?share=lost', 303); }));
});
self.addEventListener('message', function (e) {
  if (!e.data || e.data.t !== 'share-files') { return; }
  var files = pending || [];
  pending = null;
  e.source.postMessage({ t: 'share-files', files: files });
});
"""


def manifest(uploads_on: bool) -> dict:
    m = {
        "name": "Immich Bridge",
        "short_name": "Bridge",
        "description": "copyparty to Immich bridge: status, settings and uploads",
        "id": "/",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#f5f6f8",
        "theme_color": "#3b6df0",
        "icons": [
            {"src": "/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/icons/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    if uploads_on:
        m["shortcuts"] = [{"name": "Upload", "short_name": "Upload", "url": "/upload",
                           "icons": [{"src": "/icons/icon-192.png", "sizes": "192x192", "type": "image/png"}]}]
        m["share_target"] = {"action": "/upload/share", "method": "POST", "enctype": "multipart/form-data",
                             "params": {"title": "title", "files": [{"name": "files", "accept": ["image/*", "video/*", "*/*"]}]}}
    return m


def handle(h, method: str, route: str, uploads_on: bool) -> bool:
    """Serves the PWA files; True when the route was one of them."""
    if method != "GET":
        return False
    if route == "/manifest.webmanifest":
        h._send_bytes(200, json.dumps(manifest(uploads_on), indent=1).encode(), "application/manifest+json",
                      {"Cache-Control": "no-cache"})
        return True
    if route == "/sw.js":
        h._send_bytes(200, SERVICE_WORKER.encode(), "text/javascript; charset=utf-8",
                      {"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})
        return True
    if route in ICONS:
        with open(os.path.join(WEB_DIR, route.lstrip("/")), "rb") as fh:
            body = fh.read()
        h._send_bytes(200, body, "image/svg+xml" if route.endswith(".svg") else "image/png", {"Cache-Control": "max-age=86400"})
        return True
    return False
