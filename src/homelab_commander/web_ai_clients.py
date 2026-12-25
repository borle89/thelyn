"""Optional named external client management in the existing authenticated Web UI."""
from html import escape
from urllib.parse import urlsplit, urlunsplit
import ipaddress

from .policy_runtime import Role

PATH="/operator/ai-clients"
SETTINGS_PATH="/operator/mcp-settings"
PAGES = {PATH: "overview", PATH + "/chat-applications": "chat-applications",
         PATH + "/command-line": "command-line", PATH + "/api": "api"}
COPY_PATH = PATH + "/copy.js"
COPY_JS = b"""'use strict';
for (const button of document.querySelectorAll('[data-copy-input]')) {
    button.addEventListener('click', async () => {
        const input = document.getElementById(button.dataset.copyInput);
        input.focus();
        input.select();
        let copied = false;
        try {
            if (navigator.clipboard) { await navigator.clipboard.writeText(input.value); copied = true; }
        } catch (_) {}
        if (!copied) { try { copied = document.execCommand('copy'); } catch (_) {} }
        const status = document.getElementById(button.dataset.copyInput + '-status');
        status.textContent = copied ? status.dataset.copied : status.dataset.manual;
    });
}
"""

def normalize_endpoint(raw):
    """Address metadata only; never used to open a connection or grant access."""
    if not raw:
        return ""
    if len(raw) > 1024 or any(c.isspace() or ord(c) < 32 for c in raw):
        raise ValueError("invalid MCP address")
    u = urlsplit(raw)
    if (u.scheme not in ("http", "https") or not u.hostname or
            u.username is not None or u.password is not None or u.query or
            u.fragment or u.path not in ("", "/", "/mcp", "/mcp/")):
        raise ValueError("expected HTTP(S) MCP address")
    _ = u.port
    return urlunsplit((u.scheme, u.netloc, "/mcp", "", ""))

def endpoint_defaults(environ):
    """Use only the installer-provided address or a configured private HTTPS authority."""
    local = environ.get("HOMELAB_COMMANDER_AI_LOCAL_MCP_URL", "")
    public = environ.get("HOMELAB_COMMANDER_AI_PUBLIC_MCP_URL", "")
    authority = environ.get("COMMANDER_HTTP_AUTHORITY", "")
    if not local and authority:
        try:
            candidate = normalize_endpoint("https://" + authority)
            host = urlsplit(candidate).hostname
            try:
                allowed = ipaddress.ip_address(host).is_private
            except ValueError:
                allowed = host == "localhost" or host.endswith(".local")
            if allowed:
                local = candidate
        except (ValueError,TypeError):
            pass
    out=[]
    for value in (local,public):
        try:
            out.append(normalize_endpoint(value))
        except (ValueError,TypeError):
            out.append("")
    return tuple(out)

def _copy(value, key, label, t):
    return (f'<label for="{key}">{escape(label)}</label>'
            f'<div class="mcp-copy-row"><input readonly id="{key}" value="{escape(value, quote=True)}">'
            f'<button type="button" class="icon-button" data-copy-input="{key}" '
            f'aria-label="{t("Copy address", "Adresse kopieren")}" title="{t("Copy address", "Adresse kopieren")}">&#x2398;</button></div>'
            f'<span id="{key}-status" role="status" data-copied="{t("Copied", "Kopiert")}" '
            f'data-manual="{t("Copy manually", "Manuell kopieren")}"></span>')


def _h(name,value):
    return f'<input type="hidden" name="{escape(name)}" value="{escape(str(value),quote=True)}">'


def _form(csrf,command,*,path=PATH,**fields):
    return f'<form method="post" action="{path}">'+_h("csrf",csrf)+_h("command",command)+"".join(_h(k,v) for k,v in fields.items())


class AiClientPages:
    def __init__(self,registry,operator,*,defaults=("", "")):
        if operator.role is not Role.OPERATOR:
            raise ValueError("operator identity required")
        self.registry,self.operator=registry,operator
        self.defaults=defaults

    def setup_local_choices(self):
        """Use installation-host evidence, never the Web container's interfaces."""
        try:
            from .installation_inventory import local_host_addresses
        except ImportError:
            return []
        base = self.defaults[0]
        if not base:
            return []
        parsed = urlsplit(base)
        choices = []
        for address in local_host_addresses():
            literal = ipaddress.ip_address(address)
            host = f"[{literal}]" if literal.version == 6 else str(literal)
            netloc = host + (f":{parsed.port}" if parsed.port is not None else "")
            candidate = normalize_endpoint(urlunsplit((parsed.scheme, netloc, "/mcp", "", "")))
            if candidate not in choices:
                choices.append(candidate)
        return choices

    def setup_address_fields(self, lang):
        def t(en, de):
            return de if lang == "de" else en
        choices = self.setup_local_choices()
        fields = [f'<fieldset class="settings-card"><legend>{t("Local MCP address (optional)", "Lokale MCP-Adresse (optional)")}</legend>']
        if choices:
            fields.append(f'<label>{t("Detected installation host addresses", "Erkannte Adressen des Installationshosts")} <select name="setup_local">')
            fields.append(f'<option value=""{" selected" if len(choices) != 1 else ""}>{t("Choose an address", "Adresse auswählen")}</option>')
            for value in choices:
                attr = escape(value, quote=True)
                fields.append(f'<option value="{attr}"{" selected" if len(choices) == 1 else ""}>{escape(value)}</option>')
            fields.append('</select></label>')
        else:
            fields.append(f'<p>{t("No local address detected. Enter it manually or configure it later.", "Keine lokale Adresse erkannt. Manuell eingeben oder später konfigurieren.")}</p>')
        fields.append(f'<label>{t("Manual local MCP URL (overrides selection)", "Manuelle lokale MCP-URL (statt Auswahl)")} <input type="url" name="setup_local_manual" placeholder="https://192.0.2.10:18449/mcp"></label>')
        fields.append(f'<p>{t("You can change this address later in MCP settings.", "Die Adresse kann später in den MCP-Einstellungen geändert werden.")}</p></fieldset>')
        return "".join(fields)

    def validate_setup_address(self, selected, manual):
        if manual:
            return normalize_endpoint(manual)
        if selected and selected not in self.setup_local_choices():
            raise ValueError("Selected installation host address is no longer available")
        return selected

    def save_setup_address(self, local):
        if local:
            return self.registry.save_initial_local_endpoint(self.operator, local, self.defaults[1])

    def identity_names(self):
        return self.registry.identity_names(self.operator)

    def endpoint_settings(self, csrf, lang):
        """The one editable address form, hosted by MCP Settings."""
        def t(en, de):
            return de if lang == "de" else en
        local, public = self.registry.endpoints(self.operator, default=self.defaults)
        return (f'<section id="endpoint-settings" class="settings-card"><h2>{t("MCP addresses", "MCP-Adressen")}</h2>'
                + _form(csrf, "save-endpoints", path=SETTINGS_PATH)
                + f'<label>{t("Local MCP URL", "Lokale MCP-URL")} <input type="url" name="local" value="{escape(local,quote=True)}" placeholder="https://192.0.2.10:18449/mcp"></label>'
                + f'<label>{t("Public MCP URL (optional)", "&Ouml;ffentliche MCP-URL (optional)")} <input type="url" name="public" value="{escape(public,quote=True)}" placeholder="https://mcp.example.com/mcp"></label>'
                + f'<button type="submit">{t("Save addresses", "Adressen speichern")}</button></form>'
                + f'<p>{t("These addresses are displayed for client setup. They do not configure DNS, a reverse proxy, authentication or public exposure.", "Diese Adressen dienen der Client-Einrichtung. Sie konfigurieren weder DNS, Reverse Proxy, Anmeldung noch &ouml;ffentlichen Zugriff.")}</p></section>')

    def page(self,csrf,lang,*,issued=None,section="overview"):
        def t(en,de):return de if lang=="de" else en
        local, public = self.registry.endpoints(self.operator,default=self.defaults)
        body=[f'<p>{t("Distinct external MCP identities use the central Policy. Browser sign-in is unchanged.","Getrennte externe MCP-Identit&auml;ten nutzen die zentrale Policy. Die Browser-Anmeldung bleibt unver&auml;ndert.")}</p>',
              '<section><h2>'+t("MCP addresses","MCP-Adressen")+'</h2>']
        if local:
            body.append(_copy(local,"local-mcp",t("Local MCP address","Lokale MCP-Adresse"),t))
        else:
            body.append(f'<p>{t("Local MCP address not configured","Lokale MCP-Adresse nicht konfiguriert")}</p>')
        if public:
            body.append(_copy(public,"public-mcp",t("Public MCP address (configured, reachability not verified)","Öffentliche MCP-Adresse (konfiguriert, Erreichbarkeit nicht geprüft)"),t))
        else:
            body.append(f'<p>{t("Public MCP address not configured","&Ouml;ffentliche MCP-Adresse nicht konfiguriert")}</p>')
        body.append(f'<p><a href="{SETTINGS_PATH}#endpoint-settings">{t("Open MCP settings","MCP-Einstellungen öffnen")}</a></p></section>')
        if issued is not None:
            body.append(f'<section><h2>{t("Copy token now","Token jetzt kopieren")}</h2>'
                        f'<textarea readonly id="issued-token" rows="3" aria-label="Token">{escape(issued)}</textarea>'
                        f'<button type="button" class="icon-button" data-copy-input="issued-token" aria-label="{t("Copy token","Token kopieren")}" title="{t("Copy token","Token kopieren")}">&#x2398;</button>'
                        f'<span id="issued-token-status" role="status" data-copied="{t("Copied","Kopiert")}" data-manual="{t("Copy manually","Manuell kopieren")}"></span>'
                        f'<p>{t("This token is shown only once. Use Authorization: Bearer with your configured MCP endpoint and save it securely in the client.","Dieser Token wird nur einmal angezeigt. Nutze Authorization: Bearer mit deiner konfigurierten MCP-Adresse und speichere ihn sicher im Client.")}</p></section>')
        if section == "overview":
            body.append(f'<p>{t("Set up a client","Client einrichten")}: '
                        f'<a href="{PATH}/chat-applications">{t("Chat applications","Chat-Anwendungen")}</a> &middot; '
                        f'<a href="{PATH}/command-line">{t("Command line","Kommandozeile")}</a> &middot; '
                        f'<a href="{PATH}/api">API</a></p>')
            body.append(f'<section><h2>{t("Registered clients","Registrierte Clients")}</h2>')
            clients=self.registry.list(self.operator)
            if not clients:
                body.append(f'<p>{t("No clients registered","Keine Clients registriert")}</p>')
            for c in clients:
                cid=escape(c["id"])
                body.append(f'<article><h3>{escape(c["label"])}</h3>'
                            f'<p>{t("Type","Typ")}: {escape(c["kind"])} &middot; {t("Status","Status")}: '
                            f'{t("Active","Aktiv") if c["active"] else t("Revoked","Widerrufen")}</p>'
                            f'<details><summary>{t("Client details","Client-Details")}</summary><p>Client ID: {cid}</p>')
                if c["kind"]=="oidc":
                    body.append(f'<p>Issuer: {escape(c["issuer"])} &middot; Client: {escape(c["oauth_client"])} &middot; Subject: {escape(c["subject"])}</p>')
                body.append("</details>")
                if c["active"]:
                    if c["kind"]=="token":
                        body.append(_form(csrf,"rotate",client_id=c["id"])
                                    +f'<button type="submit">{t("Rotate token","Token erneuern")}</button></form>')
                    body.append(_form(csrf,"revoke",client_id=c["id"])
                                +f'<button type="submit" class="danger-button">{t("Revoke","Widerrufen")}</button></form>')
                body.append("</article>")
            body.append(f'<p>{t("Active means registered, not necessarily connected.","Aktiv bedeutet registriert, nicht zwingend verbunden.")}</p></section>')
        if section != "overview":
            context={
              "chat-applications":t("For chat applications, use the client instructions for fixed Bearer tokens or a configured remote OAuth identity.","F&uuml;r Chat-Anwendungen nutze die Anleitungen f&uuml;r feste Bearer-Tokens oder eine konfigurierte Remote-OAuth-Identit&auml;t."),
              "command-line":t("For command-line clients such as Codex CLI and Claude Code, use the reachable local or public URL and this separate Thelyn token.","F&uuml;r Kommandozeilen-Clients wie Codex CLI und Claude Code nutze die erreichbare lokale oder &ouml;ffentliche URL und diesen separaten Thelyn-Token."),
              "api":t("For provider API integrations, supply the MCP URL and this Thelyn token separately from any provider API key.","F&uuml;r Provider-API-Integrationen gib die MCP-URL und diesen Thelyn-Token getrennt vom Provider-API-Schl&uuml;ssel an.")
            }
            body.append(f'<p>{context[section]}</p>')
        if section != "overview":
            body.append('<section><h2>'+t("New token client","Neuer Token-Client")+'</h2>'
                        +_form(csrf,"create-token")
                        +f'<label>{t("Name","Name")} <input name="label" required placeholder="Codex / Claude"></label>'
                        +f'<button type="submit">{t("Create token","Token erstellen")}</button></form></section>')
        if section in ("chat-applications","api"):
            body.append('<section><h2>'+t("Register remote OAuth identity","Remote-OAuth-Identit&auml;t registrieren")+'</h2>'
                        +f'<p>{t("Only needed when an independently configured OAuth provider authenticates the remote client. This registers its verified issuer, client ID and subject as a named Thelyn client. It neither configures the provider nor issues a token. Fixed-token clients do not need this form.","Nur erforderlich, wenn ein separat konfigurierter OAuth-Anbieter den Remote-Client authentifiziert. Dies ordnet den verifizierten Issuer, Client-ID und Subject einem benannten Thelyn-Client zu. Es konfiguriert keinen Anbieter und stellt keinen Token aus. Token-Clients brauchen dieses Formular nicht.")}</p>'
                        +_form(csrf,"register-oidc")
                        +f'<label>{t("Name","Name")} <input name="label" required></label>'
                        +f'<label>{t("Verified issuer","Verifizierter Issuer")} <input name="issuer" required placeholder="https://issuer.example"></label>'
                        +'<label>OAuth client ID <input name="oauth_client" required></label>'
                        +f'<label>{t("Verified subject","Verifizierter Subject")} <input name="subject" required></label>'
                        +f'<button type="submit">{t("Register mapping","Zuordnung registrieren")}</button></form>'
                        +f'<p>{t("Use the exact claims supplied by the configured provider. Authentication still verifies the signed token and scopes.","Verwende die exakten Angaben des konfigurierten Anbieters. Die Anmeldung pr&uuml;ft weiterhin Signatur und Scopes.")}</p></section>')
        body.append(f'<script src="{COPY_PATH}" defer></script>')
        return "".join(body)

    def apply(self,fields):
        """Already authenticated, CSRF validated and single-valued form fields."""
        cmd=fields.get("command")
        if cmd=="save-endpoints" and set(fields)=={"command","local","public"}:
            self.registry.save_endpoints(self.operator, normalize_endpoint(fields["local"]),
                                         normalize_endpoint(fields["public"]))
            return None
        if cmd=="create-token" and set(fields)=={"command","label"}:
            _,token=self.registry.create_token(self.operator,fields["label"])
            return token
        if cmd=="register-oidc" and set(fields)=={"command","label","issuer","oauth_client","subject"}:
            self.registry.register_oidc(self.operator,fields["label"],issuer=fields["issuer"],
                         oauth_client=fields["oauth_client"],subject=fields["subject"])
            return None
        if cmd=="rotate" and set(fields)=={"command","client_id"}:
            return self.registry.rotate_token(self.operator,fields["client_id"])
        if cmd=="revoke" and set(fields)=={"command","client_id"}:
            if not self.registry.revoke(self.operator,fields["client_id"]):
                raise ValueError("client already revoked")
            return None
        raise ValueError("invalid client operation")
