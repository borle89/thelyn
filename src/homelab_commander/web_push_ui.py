"""Existing-operator Web Push settings page, no second sign-in."""
from html import escape

PATH = "/operator/web-push"
SCRIPT_PATH = "/pwa/push.js"


def content(public_key, csrf, language, translate):
    tr = translate
    attrs = {
        "key": public_key, "csrf": csrf, "language": language,
        "working": tr("Working…", "Wird eingerichtet…"),
        "enabled": tr("This browser subscription is saved.", "Diese Browser-Anmeldung ist gespeichert."),
        "disabled": tr("Notifications are disabled on this browser.", "Benachrichtigungen sind in diesem Browser deaktiviert."),
        "denied": tr("Notification permission was not granted.", "Benachrichtigungen wurden nicht erlaubt."),
        "unsupported": tr("This browser does not support Web Push here.", "Dieser Browser unterstützt hier keine Push-Benachrichtigungen."),
        "error": tr("Could not save this browser subscription. Please try again.", "Diese Browser-Anmeldung konnte nicht gespeichert werden. Bitte erneut versuchen."),
    }
    data = " ".join(f'data-{key}="{escape(value, quote=True)}"' for key, value in attrs.items())
    return (f'<section id="web-push" {data}><p>'
            f'{tr("Choose whether this browser receives approval notifications. Approval itself still takes place in Thelyn.", "Wähle, ob dieser Browser Freigabebenachrichtigungen empfängt. Die Freigabe selbst erfolgt weiterhin in Thelyn.")}'
            f'</p><p><button id="push-enable" type="button" disabled>{tr("Enable notifications", "Benachrichtigungen aktivieren")}</button> '
            f'<button id="push-disable" type="button" disabled>{tr("Disable notifications", "Benachrichtigungen deaktivieren")}</button></p>'
            '<p id="push-status" role="status" aria-live="polite"></p></section>'
            '<script defer src="/pwa/push.js"></script>')


SCRIPT = """
(() => {
  const panel = document.getElementById('web-push');
  if (!panel) return;
  const enable = document.getElementById('push-enable');
  const disable = document.getElementById('push-disable');
  const status = document.getElementById('push-status');
  const show = key => { status.textContent = panel.dataset[key]; };
  if (!window.isSecureContext || !('serviceWorker' in navigator) ||
      !('PushManager' in window) || !('Notification' in window)) {
    show('unsupported'); return;
  }
  const keyBytes = value => {
    const padded = value.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - value.length % 4) % 4);
    return Uint8Array.from(atob(padded), character => character.charCodeAt(0));
  };
  const save = async details => {
    const response = await fetch('/operator/web-push', {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({csrf: panel.dataset.csrf, ...details})
    });
    if (!response.ok) throw Error('subscription request failed');
  };
  const buttons = value => { enable.disabled = value; disable.disabled = value; };
  const worker = async () => {
    const reg = await navigator.serviceWorker.getRegistration('/');
    if (!reg || !reg.active) throw Error('service worker unavailable');
    return reg;
  };
  // No permission or subscription request occurs on load.
  buttons(false);
  enable.addEventListener('click', async () => {
    buttons(true); show('working');
    try {
      const permission = Notification.permission === 'granted'
        ? 'granted' : await Notification.requestPermission();
      if (permission !== 'granted') { show('denied'); return; }
      const reg = await worker();
      let subscription = await reg.pushManager.getSubscription();
      if (!subscription) {
        subscription = await reg.pushManager.subscribe({
          userVisibleOnly: true, applicationServerKey: keyBytes(panel.dataset.key)
        });
      }
      await save({action: 'subscribe', subscription: subscription.toJSON(), language: panel.dataset.language});
      show('enabled');
    } catch (_) { show('error'); }
    finally { buttons(false); }
  });
  disable.addEventListener('click', async () => {
    buttons(true); show('working');
    try {
      const reg = await worker();
      const subscription = await reg.pushManager.getSubscription();
      if (subscription) {
        await save({action: 'unsubscribe', endpoint: subscription.endpoint});
        await subscription.unsubscribe();
      }
      show('disabled');
    } catch (_) { show('error'); }
    finally { buttons(false); }
  });
})();
""".encode()
