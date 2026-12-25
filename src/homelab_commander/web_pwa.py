"""Installable shell and notification receiving foundation.

Assets are public, static and free of operator data. The worker never caches
pages, credentials, API responses or operator actions; existing auth applies.
"""
import json

from .web_pwa_icons import APPLE_ICON, ICON_192, ICON_512, ICON_MASKABLE_512

HEAD = ('<link rel="manifest" href="/manifest.webmanifest">'
        '<link rel="apple-touch-icon" href="/pwa/apple-touch-icon.png">'
        '<meta name="theme-color" content="#11181f">'
        '<meta name="apple-mobile-web-app-capable" content="yes">'
        '<script defer src="/pwa/install.js"></script>')

STYLE = """
#pwa-install[hidden] { display:none !important; }
@media (display-mode:standalone) {
  body { padding-top:env(safe-area-inset-top, 0px); padding-bottom:env(safe-area-inset-bottom, 0px); }
  .sidebar #primary-navigation { padding-top:max(.7rem, env(safe-area-inset-top, 0px)); }
}
"""

MANIFEST = json.dumps({
    "id": "/", "name": "Thelyn", "short_name": "Thelyn",
    "start_url": "/", "scope": "/", "display": "standalone",
    "background_color": "#11181f", "theme_color": "#11181f",
    "icons": [
        {"src": "/pwa/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/pwa/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/pwa/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}).encode()

INSTALL_JS = """
(() => {
  if (!window.isSecureContext || !('serviceWorker' in navigator)) return;
  navigator.serviceWorker.register('/service-worker.js', {scope: '/'}).catch(() => {});
  const button = document.getElementById('pwa-install');
  if (!button) return;
  let promptEvent = null;
  window.addEventListener('beforeinstallprompt', event => {
    event.preventDefault();
    promptEvent = event;
    button.hidden = false;
  });
  button.addEventListener('click', async () => {
    if (!promptEvent) return;
    const event = promptEvent;
    promptEvent = null;
    button.hidden = true;
    try { await event.prompt(); } catch (_) {}
  });
  window.addEventListener('appinstalled', () => {
    promptEvent = null;
    button.hidden = true;
  });
})();
""".encode()

WORKER_JS = """
'use strict';
const APPROVALS = '/operator/approvals';
const validJob = value => typeof value === 'string' && /^[0-9a-f]{32}$/.test(value);

// Only the app start page has a neutral offline fallback. Leave every
// other navigation (including OIDC), API request and action to the browser.
self.addEventListener('fetch', event => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== 'GET' || request.mode !== 'navigate' ||
      url.origin !== self.location.origin || url.pathname !== '/' || url.search) return;
  event.respondWith(fetch(request).catch(() => new Response(
    '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Thelyn offline</title><p>Thelyn is unreachable. Please try again when connected.</p><p>Thelyn ist nicht erreichbar. Bitte versuche es erneut, sobald eine Verbindung besteht.</p></html>',
    {status: 503, headers: {'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store'}})));
});

// Render generic notification content for the existing approval queue.
// Render fixed safe localized content, never a payload-supplied title/body/URL.
self.addEventListener('push', event => {
  let payload;
  try { payload = event.data && event.data.json(); } catch (_) { return; }
  if (!payload || payload.type !== 'approval_request') return;
  const german = payload.language === 'de';
  const job = validJob(payload.job_id) ? payload.job_id : null;
  event.waitUntil(self.registration.showNotification('Thelyn', {
    body: german ? 'Eine Freigabe wartet auf deine Entscheidung.' : 'An approval awaits your decision.',
    icon: '/pwa/icon-192.png',
    tag: job ? 'thelyn-approval-' + job : 'thelyn-approval',
    data: {type: 'approval_request', job_id: job}
  }));
});

// Always navigate to the existing normal authenticated approval center.
// The approval card anchor contract is shared with the existing approval queue.
self.addEventListener('notificationclick', event => {
  if (!event.notification.data || event.notification.data.type !== 'approval_request') return;
  event.notification.close();
  event.waitUntil((async () => {
    const job = event.notification.data.job_id;
    const target = new URL(APPROVALS + (validJob(job) ? '#approval-' + job : ''), self.location.origin).href;
    for (const client of await self.clients.matchAll({type: 'window', includeUncontrolled: true})) {
      if (new URL(client.url).origin !== self.location.origin) continue;
      try {
        const opened = await client.navigate(target);
        if (opened) { await opened.focus(); return; }
      } catch (_) {}
    }
    await self.clients.openWindow(target);
  })());
});
""".encode()


def assets():
    return {
        "/manifest.webmanifest": ("application/manifest+json", MANIFEST),
        "/service-worker.js": ("application/javascript; charset=utf-8", WORKER_JS),
        "/pwa/install.js": ("application/javascript; charset=utf-8", INSTALL_JS),
        "/pwa/icon-192.png": ("image/png", ICON_192),
        "/pwa/icon-512.png": ("image/png", ICON_512),
        "/pwa/icon-maskable-512.png": ("image/png", ICON_MASKABLE_512),
        "/pwa/apple-touch-icon.png": ("image/png", APPLE_ICON),
    }
