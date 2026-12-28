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
        "https": tr("HTTPS is required for notifications. See the Web UI HTTPS setup.", "Für Benachrichtigungen ist HTTPS erforderlich. Siehe HTTPS-Einrichtung für die Weboberfläche."),
        "unsupported": tr("This browser does not support Web Push here.", "Dieser Browser unterstützt hier keine Push-Benachrichtigungen."),
        "error": tr("Could not save this browser subscription. Please try again.", "Diese Browser-Anmeldung konnte nicht gespeichert werden. Bitte erneut versuchen."),
    }
    data = " ".join(f'data-{key}="{escape(value, quote=True)}"' for key, value in attrs.items())
    return (f'<section id="web-push" {data}><p>'
            f'{tr("Choose whether this browser receives approval notifications. Approval itself still takes place in Thelyn.", "Wähle, ob dieser Browser Freigabebenachrichtigungen empfängt. Die Freigabe selbst erfolgt weiterhin in Thelyn.")}'
            f'</p><p><button id="push-enable" type="button" disabled>{tr("Enable notifications", "Benachrichtigungen aktivieren")}</button> '
            f'<button id="push-disable" type="button" disabled>{tr("Disable notifications", "Benachrichtigungen deaktivieren")}</button></p>'
            '<p id="push-status" role="status" aria-live="polite"></p><p id="push-https" hidden><a href="/operator/web-push/https">'
            + tr('Web UI HTTPS setup', 'HTTPS-Einrichtung der Weboberfläche') + '</a></p></section>'
            '<script defer src="/pwa/push.js"></script>')


SCRIPT = """
(() => {
  const panel = document.getElementById('web-push');
  if (!panel) return;
  const enable = document.getElementById('push-enable');
  const disable = document.getElementById('push-disable');
  const status = document.getElementById('push-status');
  const show = key => { status.textContent = panel.dataset[key]; };
  if (!window.isSecureContext) {
    show('https'); document.getElementById('push-https').hidden = false;
    enable.hidden = true; disable.hidden = true; return;
  }
  if (!('serviceWorker' in navigator) ||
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
    return response.json();
  };
  const buttons = value => { enable.disabled = value; disable.disabled = value; };
  const worker = async () => {
    let reg = await navigator.serviceWorker.getRegistration('/');
    if (!reg) reg = await navigator.serviceWorker.register('/service-worker.js', {scope: '/'});
    if (!reg.active) reg = await navigator.serviceWorker.ready;
    if (!reg || !reg.active) throw Error('service worker unavailable');
    return reg;
  };
  const state = enabled => { enable.disabled = enabled; disable.disabled = !enabled; show(enabled ? 'enabled' : 'disabled'); };
  const reconcile = async () => {
    buttons(true); show('working');
    try {
      const reg = await worker();
      const subscription = await reg.pushManager.getSubscription();
      if (!subscription) { state(false); return; }
      const result = await save({action: 'status', endpoint: subscription.endpoint});
      state(result.subscribed);
    } catch (_) { buttons(false); show('error'); }
  };
  // No permission or subscription request occurs on load.
  reconcile();
  enable.addEventListener('click', async () => {
    buttons(true); show('working');
    try {
      const permission = Notification.permission === 'granted'
        ? 'granted' : await Notification.requestPermission();
      if (permission !== 'granted') { state(false); show('denied'); return; }
      const reg = await worker();
      let subscription = await reg.pushManager.getSubscription();
      if (!subscription) {
        subscription = await reg.pushManager.subscribe({
          userVisibleOnly: true, applicationServerKey: keyBytes(panel.dataset.key)
        });
      }
      await save({action: 'subscribe', subscription: subscription.toJSON(), language: panel.dataset.language});
      state(true);
    } catch (_) { buttons(false); show('error'); }
  });
  disable.addEventListener('click', async () => {
    buttons(true); show('working');
    try {
      const reg = await worker();
      const subscription = await reg.pushManager.getSubscription();
      if (subscription) {
        await save({action: 'unsubscribe', endpoint: subscription.endpoint});
        if (!await subscription.unsubscribe()) throw Error('unsubscribe failed');
      }
      state(false);
    } catch (_) { buttons(false); show('error'); }
  });
})();
""".encode()


def https_help(tr):
    return ("<p>" + tr("On the Web UI host, install Caddy using your operating system's package instructions. Use the existing Web UI listener address and port from the deployment's .env (COMMANDER_WEB_UI_PUBLISH_IP and COMMANDER_WEB_UI_PUBLISH_PORT). A fresh default installation normally uses a LAN address, not loopback. Choose a private DNS name that resolves to this host from your devices and permit access to port 443 only on your private network.", "Installiere Caddy auf dem Web-UI-Host gemäß der Paketverwaltung deines Betriebssystems. Verwende die bestehende Adresse und den Port der Weboberfläche aus der .env der Installation (COMMANDER_WEB_UI_PUBLISH_IP und COMMANDER_WEB_UI_PUBLISH_PORT). Eine neue Standardinstallation verwendet normalerweise eine LAN-Adresse, nicht Loopback. Wähle einen privaten DNS-Namen, der auf den Host zeigt, und erlaube Port 443 nur im privaten Netzwerk.") + "</p><p>" + tr("For a local certificate, put the following in /etc/caddy/Caddyfile, replacing the name, listener address and port, then run sudo systemctl enable --now caddy and sudo systemctl reload caddy:", "Für ein lokales Zertifikat trage Folgendes in /etc/caddy/Caddyfile ein, ersetze Name, Listener-Adresse und Port und führe sudo systemctl enable --now caddy und sudo systemctl reload caddy aus:") + "</p><pre>thelyn.home.arpa {\n    tls internal\n    reverse_proxy 127.0.0.1:18544\n}</pre><p>" + tr("Caddy renews its leaf certificate automatically while running. Export its local root certificate from /var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt and install it as a trusted CA on each device; on Android use Settings → Security → encryption and credentials → install a CA certificate. Firefox may require its own CA trust settings. Transfer only the root certificate, never the private key. Check that the browser trusts the HTTPS address without warnings and revisit trust if the root CA changes.", "Caddy erneuert das Serverzertifikat automatisch, solange es läuft. Exportiere das lokale Root-Zertifikat aus /var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt und installiere es als vertrauenswürdige CA auf jedem Gerät; unter Android über Einstellungen → Sicherheit → Verschlüsselung und Anmeldedaten → CA-Zertifikat installieren. Firefox kann eigene CA-Vertrauenseinstellungen benötigen. Übertrage nur das Root-Zertifikat, niemals den privaten Schlüssel. Prüfe, dass der Browser die HTTPS-Adresse ohne Warnung öffnet; bei einem Wechsel der Root-CA ist erneutes Vertrauen nötig.") + "</p><p>" + tr("Alternatively configure an existing private reverse proxy with a trusted certificate for the same DNS name, forwarding all paths to the configured Web UI listener. Follow its certificate renewal procedure and verify the renewed chain. No public exposure is required. Open the HTTPS address, sign in, and return to Browser notifications. Localhost is also a secure context on the same device.", "Alternativ verwende einen vorhandenen privaten Reverse-Proxy mit vertrauenswürdigem Zertifikat für denselben DNS-Namen und leite alle Pfade an die konfigurierte Adresse der Weboberfläche weiter. Erneuere das Zertifikat nach dessen Anleitung und prüfe die Zertifikatskette. Eine öffentliche Freigabe ist nicht nötig. Öffne die HTTPS-Adresse, melde dich an und kehre zu Browser-Benachrichtigungen zurück. Localhost ist auf demselben Gerät ebenfalls ein sicherer Kontext.") + "</p><p>" + tr("Select the HTTPS Web mode when installing Thelyn with <code>--web-mode https</code>. To switch an existing standard installation, edit its deployment directory's <code>.env</code>, set <code>COMMANDER_WEB_ACCESS_MODE='https'</code>, and recreate only the Web UI from that directory:", "Wähle bei der Installation von Thelyn <code>--web-mode https</code>. Um eine bestehende Standardinstallation umzustellen, setze in der <code>.env</code> ihres Installationsverzeichnisses <code>COMMANDER_WEB_ACCESS_MODE='https'</code> und erstelle nur die Weboberfläche aus diesem Verzeichnis neu:") + "</p><pre>docker compose --env-file .env up -d --force-recreate web-ui</pre><p>" + tr("Use your configured Compose arguments if they differ. Then sign in through the trusted HTTPS proxy; an old HTTP session is not reused.", "Verwende gegebenenfalls deine konfigurierten Compose-Argumente. Melde dich anschließend über den vertrauenswürdigen HTTPS-Proxy an; die vorherige HTTP-Sitzung wird nicht übernommen.") + '</p><p><a href="/operator/web-push">' + tr("Browser notifications", "Browser-Benachrichtigungen") + "</a></p>")
