# Erster Browser-Login (Deutsch)

Für eine neue native Weboberfläche `compose.bootstrap.yaml` zusätzlich zum
Basismanifest `compose.yaml` laden. Das ist eine Alternative zu
`compose.operator.yaml`, kein automatischer Wechsel bestehender Anmeldungen.

1. `COMMANDER_WEB_UI_STATE_DIR` auf ein privates Verzeichnis mit Modus
   `0700` setzen, das dem Benutzer der Weboberfläche gehört.
   `COMMANDER_WEB_UI_TARGET_PROFILES_DIR` enthält `rest.json` und `mcp.json`
   (leer jeweils `{}`). Zustand und Schlüssel nicht im selben Profilordner ablegen.
2. In einer privaten Konsole mit denselben Compose-Dateien und Env-Werten
   des Webdiensts einmalig das Startpasswort erzeugen:

   ```sh
   docker compose -f packaging/web-ui/compose.yaml \
     -f packaging/web-ui/compose.bootstrap.yaml run --rm --no-deps \
     --entrypoint python web-ui -c 'import os; from homelab_commander.web_bootstrap import WebBootstrap; print(WebBootstrap(os.environ["HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR"]).initialize() or "Setup bereits vorbereitet")'
   ```

3. Start the web service and open `/setup` through the existing protected
   browser route. Enter the desired username (default Admin), initial
   password, personal password and its confirmation. The initial password
   cannot authenticate operator pages and is consumed on successful setup.
4. Successful setup opens the signed-in operator UI directly. For later
   local sign-in use `/login` with that username and personal password.
   Existing MCP credentials are unchanged.

Nicht in einem Deployment-Log oder im Chat festhalten. Der Webdienst
startet lokal mit Loopback-Freigabe; für Fernzugriff vorhandenen HTTPS-
Proxy separat anbinden. OIDC für den Browser ist optional. Die vorhandene MCP-OIDC-Konfiguration bleibt bestehen.

## Vor der Freigabe prüfen

- **Gleiche Ziele:** Den vorhandenen Provider-Zugriff und die bestehenden
  Secret-Verweise im Webprofil bereitstellen. API-Profile, die beide
  Dienste verwenden sollen, am MCP lesend und an der Weboberfläche im
  eigens dafür vorgesehenen Ordner beschreibbar einhängen. Vorhandene
  Profil-Dateien übernehmen, nicht durch leere ersetzen. Nach einer
  Änderung den Web-Katalog beziehungsweise betroffene Sitzungen neu laden.
- **Audit:** Wenn der Core bereits in eine Datei schreibt, zusätzlich
  `compose.audit.yaml` laden und `COMMANDER_WEB_UI_AUDIT_FILE` auf diese
  bestehende Datei setzen. Die Oberfläche liest sie nur. Ein MCP-Kindprozess
  der Weboberfläche braucht seinen eigenen Audit-Ausgabepfad oder den
  vorgesehenen stderr-Modus; nicht den lesenden Mount als Schreibziel
  eintragen. Ohne Datei gibt es keine Live-Historie.
- **Freigaben:** Diese Seite zeigt aufgezeichnete Ereignisse. Sie zeigt
  keine offenen Anfragen an. Einmalige Freigaben können optional über den
  getrennten Betreiber-Ausstellungsdienst aus [WEB-OPERATIONS](../../docs/WEB-OPERATIONS.md)
  erteilt werden.
- **Abnahme:** In einem getrennten Browserprofil den Wechsel des
  Startpassworts ausführen. Nach Neustart darf es nicht mehr gelten.
  Anschließend mit dem neuen Passwort API-Eingabe und Audit öffnen,
  InfraScan abfragen und die sichtbaren Ziele mit dem bestehenden
  Thelyn vergleichen. API-Schreibtests nur mit einem Testprofil.
- **Rückweg:** Beim Abbruch nur den separaten Webdienst anhalten und seinen
  Proxy-Eintrag zurücknehmen. MCP-Dienst, Zugangsdaten und bestehende
  Profile bleiben erhalten.

## Optional: OIDC nach der Ersteinrichtung

1. Zuerst das Startpasswort lokal ändern und die Betreiber-Anmeldung testen.
   Beim gewählten Anbieter einen eigenen OpenID-Connect-Webclient einrichten.
   Die Browser-Callback-URL ist exakt `https://<Webhost>/oidc/callback`;
   nicht den vorhandenen MCP-Client oder dessen Callback wiederverwenden.
2. Wenn das Image PyJWT mit Krypto-Unterstützung bereits enthält, kann es
   direkt als Web-Image dienen. Alternativ aus dem gewählten Thelyn-Image
   mit `packaging/web-ui/Dockerfile.oidc` ein optionales Web-Image bauen
   (Build-Argument `COMMANDER_BASE_IMAGE`) oder das Python-Extra
   `homelab-commander[web-oidc]` installieren.
3. Im Env-Profil **nur des Webdiensts** hinterlegen:
   - `HOMELAB_COMMANDER_WEB_OIDC_ISSUER`: der genaue HTTPS-Issuer
   - `HOMELAB_COMMANDER_WEB_OIDC_CLIENT_ID`: Client-ID für die native Oberfläche
   - `HOMELAB_COMMANDER_WEB_OIDC_SUBJECT`: stabiler OIDC-Subject des ausdrücklich gewählten Betreibers, keine E-Mail
   - `HOMELAB_COMMANDER_WEB_OIDC_REDIRECT_URI`: die oben registrierte HTTPS-Callback-URL
   - Falls der Client ein Geheimnis benötigt: `HOMELAB_COMMANDER_WEB_OIDC_CLIENT_SECRET_FILE` als Pfad im Web-Container zu einer lesend eingebundenen Secret-Datei (Client-Authentifizierung `client_secret_basic`). Ohne Datei wird ein öffentlicher Client mit PKCE verwendet.
4. Webdienst neu starten und **Mit OIDC anmelden** in einer separaten
   Browsersitzung testen. Nur die konfigurierte Issuer/Subject-Kombination
   hat Betreiberzugriff. Lokal bleibt das Passwort auch bei Ausfall oder
   Deaktivierung von OIDC nutzbar. Es wird nichts am MCP-Katalogzugriff geändert.

Browser-Sitzungen sind lokal zum Webprozess; ein Neustart meldet sie ab.
Der Abmeldepfad beendet die Thelyn-Sitzung, nicht die Sitzung beim Anbieter.
Pocket ID ist ein mögliches Beispiel, aber weder eingerichtet noch erforderlich.

## Native operator account and browser sign-in (English)

For a genuinely fresh installation with the existing bootstrap directory configured,
generate the initial password through the local setup command. It is valid for
15 minutes and is consumed atomically when setup succeeds. If the password
expires before setup, run the same local initialization command again; it
generates a replacement for the pending setup only. A ready account is never
reset by initialization. The first-run browser form has the editable username
(default Admin), initial password, new password and repeated new password.
Successful submission also opens the native operator session, so no additional
sign-in prompt is needed.

Afterward, local sign-in at /login accepts the selected username and password.
The default browser session expires after one hour of inactivity and resets the
idle clock on operator requests. Remember me retains the browser cookie across
browser closes using the existing eight-hour browser-session persistence interval
for now; a configurable longer maximum is a separate decision. Logout revokes
browser sessions without stopping jobs. Existing local Basic clients continue
using their established account and password; MCP credentials remain separate.

Existing ready operator databases migrate additively, retaining their previous
username (operator for the legacy fixed-username mode), password and configured
Pocket ID access. A legacy pending setup obtains one limited setup window.
Existing Pocket ID configuration with an explicitly configured verified subject
continues to work directly; the previously approved issuer/subject binding is
stored on its next successful verified sign-in. An optional provider configured
without a subject can instead be linked through the account/settings page from
the authenticated local session. Initiation requires the existing operator CSRF
value and the callback requires that local session again; the provider's verified
issuer and subject, never a display name, bind to the same account. Once linked,
the operator may use Pocket ID directly or sign in locally without a second
password prompt. An already linked identity cannot be replaced implicitly.
Existing OIDC browser-session behavior is preserved. Full account rename/settings
and an operator-defined remembered-session lifetime remain later UI work.
