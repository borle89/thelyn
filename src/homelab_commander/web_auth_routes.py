"""Browser operator/session authentication HTTP handlers."""
from __future__ import annotations
from hmac import compare_digest
from html import escape
import sqlite3
from urllib.parse import parse_qs, urlsplit
from .web_bootstrap import WebBootstrapError
from .web_oidc import FLOW_COOKIE, WebOIDC, cookie, cookie_value


def auth_handler(
    *,
    operator,
    oidc,
    bootstrap,
    local_enabled,
    pages,
    ai_client_pages,
    oidc_linked,
    BootstrapOperatorAuth,
    _SESSION_STATUS,
    _t,
    _subpage,
):
    """Bind the existing authentication/session services, without policy changes."""
    class AuthHandler:
        def _browser_session_valid(self, *, touch=True):
            cookies = self.headers.get_all("Cookie", [])
            return bool(operator is not None and (
                (oidc and oidc.valid(cookies))
                or (bootstrap is not None and isinstance(operator, BootstrapOperatorAuth)
                    and operator.sessions.username(cookies, touch=touch))))

        def _operator_valid(self):
            return bool(operator is not None and (
                self._browser_session_valid()
                or operator.valid(self.headers.get_all("Authorization", []))))

        def _browser_login_target(self):
            if operator is None:
                return None
            if local_enabled:
                try:
                    return "/login" if bootstrap.state() == "ready" else None
                except WebBootstrapError:
                    return None
            return "/oidc/login" if oidc else None

        def _browser_document(self):
            """Only HTML document navigation uses interactive login redirects."""
            if self.headers.get_all("Authorization", []):
                return False
            try:
                url = urlsplit(self.path)
                path = url.path
            except ValueError:
                return False
            if path == _SESSION_STATUS or path in pages or path.endswith(".js"):
                return False
            if not (path.startswith("/operator/") or path in {
                    "/", "/inventory", "/webhooks", "/api/providers", "/logout",
                    "/oidc/logout", "/oidc/session"}):
                return False
            if path == "/operator/history":
                try:
                    if parse_qs(url.query, max_num_fields=16).get("format", [None])[0] not in {None, "html"}:
                        return False
                except ValueError:
                    return False
            accept = {part.split(";", 1)[0].strip().lower() for part in self.headers.get("Accept", "").split(",")}
            if not accept.intersection({"text/html", "application/xhtml+xml"}):
                return False
            mode = self.headers.get("Sec-Fetch-Mode")
            dest = self.headers.get("Sec-Fetch-Dest")
            return mode in {None, "navigate"} and dest in {None, "document"}

        def _login_redirect(self):
            target = self._browser_login_target() if self._browser_document() else None
            if not target:
                return False
            self._send(303, "text/plain; charset=utf-8", b"", location=target)
            return True

        def _require_operator(self):
            if not self._operator_valid():
                if not self._login_redirect():
                    self._send(401, "text/plain; charset=utf-8", _t("Thelyn operator authentication required", "Thelyn-Betreiberanmeldung erforderlich").encode())
                return False
            return True

        def _setup(self):
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 8192:
                    raise ValueError
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError
                form = parse_qs(raw.decode("utf-8"), strict_parsing=True, keep_blank_values=True,
                                max_num_fields=7, errors="strict")
                required = {"csrf", "start", "new", "repeat"}
                optional = {"username", "setup_local", "setup_local_manual"}
                if not required <= set(form) <= required | optional or any(len(v) != 1 for v in form.values()):
                    raise ValueError
                if not compare_digest(form["csrf"][0].encode("utf-8"), operator.setup_csrf.encode()):
                    self.send_error(403)
                    return
                if form["new"][0] != form["repeat"][0]:
                    raise ValueError
                username = form.get("username", ["operator"])[0]
                selected = form.get("setup_local", [""])[0]
                manual = form.get("setup_local_manual", [""])[0]
                if ai_client_pages is None and (selected or manual):
                    raise ValueError
                local_address = ai_client_pages.validate_setup_address(selected, manual) if ai_client_pages is not None else ""
                if not bootstrap.complete_setup(form["start"][0], form["new"][0], username):
                    self.send_error(403)
                    return
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            except WebBootstrapError:
                self.send_error(503)
                return
            location = "/"
            if local_address:
                try:
                    if not ai_client_pages.save_setup_address(local_address):
                        location = "/operator/mcp-settings#endpoint-settings"
                except (OSError, sqlite3.Error):
                    # Operator setup already succeeded; the address can be saved on Settings.
                    location = "/operator/mcp-settings#endpoint-settings"
            self._send(303, "text/plain; charset=utf-8", b"", location=location,
                       cookies=(operator.sessions.begin(username),))

        def _local_form(self, *, fields, optional=(), max_length=8192):
            if (len(self.headers.get_all("Content-Length", [])) != 1
                    or self.headers.get("Transfer-Encoding")
                    or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                raise ValueError
            length = int(self.headers["Content-Length"])
            if not 0 < length <= max_length:
                raise ValueError
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError
            values = parse_qs(raw.decode("utf-8"), strict_parsing=True, keep_blank_values=True,
                              max_num_fields=len(fields)+len(optional), errors="strict")
            if not set(fields) <= values.keys() <= set(fields) | set(optional) or any(len(v) != 1 for v in values.values()):
                raise ValueError
            return {k: v[0] for k, v in values.items()}

        def _local_login_page(self, *, invalid_credentials=False):
            form = ('<form method="post" action="/login">'
                    f'<input type="hidden" name="csrf" value="{escape(operator.setup_csrf)}">'
                    f'<p><label>{_t("Username", "Benutzername")} <input name="username" autocomplete="username" required></label></p>'
                    f'<p><label>{_t("Password", "Passwort")} <input type="password" name="password" autocomplete="current-password" required></label></p>'
                    f'<p><label class="remember-session"><input type="checkbox" name="remember" value="1"><span>{_t("Remember me", "Angemeldet bleiben")}</span></label></p>'
                    f'<button type="submit">{_t("Sign in", "Anmelden")}</button></form>')
            if oidc_linked():
                form += f'<p><a href="/oidc/login">{_t("Sign in with Pocket ID", "Mit Pocket ID anmelden")}</a></p>'
            if invalid_credentials:
                form = (f'<p class="login-error" role="alert">{_t("Incorrect username or password.", "Benutzername oder Passwort falsch.")}</p>' + form)
            self._send(403 if invalid_credentials else 200, "text/html; charset=utf-8", _subpage(_t("Sign in", "Anmelden"), form).encode())

        def _local_login(self):
            try:
                values = self._local_form(fields=("csrf", "username", "password"), optional=("remember",))
                if (not compare_digest(values["csrf"].encode(), operator.setup_csrf.encode())
                        or values.get("remember", "0") not in {"0", "1"}):
                    self.send_error(403)
                    return
                if not bootstrap.verify_operator(values["password"], values["username"]):
                    self._local_login_page(invalid_credentials=True)
                    return
            except (ValueError, UnicodeError, OSError, WebBootstrapError):
                self.send_error(403)
                return
            try:
                session = operator.sessions.begin(values["username"], values.get("remember") == "1")
            except (OSError, WebBootstrapError):
                self.send_error(503)
                return
            self._send(303, "text/plain", b"", location="/", cookies=(session,))

        def _local_logout(self):
            if not self._require_operator():
                return
            try:
                values = self._local_form(fields=("csrf",))
                if not compare_digest(values["csrf"].encode(), operator.csrf.encode()):
                    raise ValueError
            except (ValueError, UnicodeError, OSError):
                self.send_error(403)
                return
            try:
                cookies = [operator.sessions.logout(self.headers.get_all("Cookie", []))]
            except (OSError, WebBootstrapError):
                self.send_error(503)
                return
            if oidc is not None:
                cookies.append(oidc.logout(self.headers.get_all("Cookie", [])))
            self._send(303, "text/plain", b"", location=(self._browser_login_target() if self._browser_document() else None) or "/", cookies=cookies)

        def _oidc_get(self, path, query):
            try:
                if self.command != "GET" or bootstrap.state() != "ready":
                    self.send_error(404)
                    return
                if path == "/oidc/session" and not query:
                    if not self._require_operator():
                        return
                    form = ('<form method="post" action="/oidc/logout">'
                            f'<input type="hidden" name="csrf" value="{escape(operator.csrf)}">'
                            f'<button type="submit">{_t("Sign out of OIDC", "OIDC-Sitzung abmelden")}</button></form>')
                    self._send(200, "text/html; charset=utf-8", _subpage(f"{_t('Operator sign-in', 'Betreiber-Anmeldung')}", form).encode())
                    return
                if path == "/oidc/login" and not query:
                    url, flow_cookie = oidc.begin()
                    self._send(303, "text/plain", b"", location=url, cookies=(flow_cookie,))
                    return
                if path != "/oidc/callback" or len(query) > 8192:
                    self.send_error(400)
                    return
                values = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=4)
                # Some providers echo the granted scope. It is not used to authorize the session.
                if (not {"state", "code"} <= values.keys() <= {"state", "code", "iss", "scope"}
                        or any(len(v) != 1 for v in values.values())
                        or not values["state"][0] or not values["code"][0]
                        or values.get("iss", [oidc.issuer])[0] != oidc.issuer):
                    self.send_error(403)
                    return
                flow = cookie_value(self.headers.get_all("Cookie", []), FLOW_COOKIE)
                if isinstance(oidc, WebOIDC):
                    local_signed = local_enabled and bool(operator.sessions.username(self.headers.get_all("Cookie", []))
                                                         or operator.valid(self.headers.get_all("Authorization", [])))
                    session = oidc.finish(flow, values["state"][0], values["code"][0], allow_link=local_signed)
                else:
                    session = oidc.finish(flow, values["state"][0], values["code"][0])
            except Exception:
                # The provider or token library can raise several exception types.
                # Never echo details, since they can contain credentials or tokens.
                self.send_error(403)
                return
            self._send(303, "text/plain", b"", location="/",
                       cookies=(session, cookie(FLOW_COOKIE, "", 0)))

        def _oidc_link(self):
            if not self._require_operator():
                return
            try:
                values = self._local_form(fields=("csrf",))
                if not compare_digest(values["csrf"].encode(), operator.csrf.encode()):
                    raise ValueError
                url, flow_cookie = oidc.begin(link=True)
            except Exception:
                self.send_error(403)
                return
            self._send(303, "text/plain", b"", location=url, cookies=(flow_cookie,))

        def _oidc_logout(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 2048:
                    raise ValueError
                fields = parse_qs(self.rfile.read(length).decode(), strict_parsing=True, max_num_fields=1)
                if set(fields) != {"csrf"} or len(fields["csrf"]) != 1 or not compare_digest(
                        fields["csrf"][0].encode(), operator.csrf.encode()):
                    raise ValueError
            except (ValueError, UnicodeError, OSError):
                self.send_error(403)
                return
            headers = self.headers.get_all("Cookie", [])
            cleared = [oidc.logout(headers)]
            if local_enabled and operator.sessions.username(headers):
                cleared.append(operator.sessions.logout(headers))
            self._send(303, "text/plain", b"", location=(self._browser_login_target() if self._browser_document() else None) or "/", cookies=cleared)

    return AuthHandler
