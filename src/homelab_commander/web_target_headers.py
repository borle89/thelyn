"""Atomic edits of header fields on configured REST/MCP targets."""
from __future__ import annotations

import hashlib
from html import escape
import json
import os
from pathlib import Path
import tempfile
import re
from threading import Lock
from urllib.parse import urlencode, urlsplit

from .external_mcp import CONFIG as MCP_CONFIG, _TRANSPORT_HEADERS, configured_external_mcp
from .fritz_provider import ENV as FRITZ_CONFIG, fritz_operations
from .http_headers import api_key_header, configured_headers
from .targets import load_target_map
from .rest_provider import RestError, configured_rest_providers

_FIELDS = {"api_key_header", "kind", "target", "revision", "csrf", "name", "type", "entry", "prefix"}
_KEY = {"rest": "HOMELAB_COMMANDER_REST_CONFIG", "mcp": MCP_CONFIG, "fritz": FRITZ_CONFIG}
_LABEL = {"rest": ("REST", "REST"), "mcp": ("External MCP servers", "Externe MCPs"),
          "fritz": ("FRITZ!Box", "FRITZ!Box")}
_SECRET_HEADERS = {"authorization", "proxy-authorization", "cookie", "x-api-key", "api-key"}


class HeaderConflict(ValueError):
    """The configuration was edited after this form was opened."""


def _validate_headers(kind, spec):
    auth = spec.get("auth")
    reserved = {"content-type"} if kind == "rest" else set(_TRANSPORT_HEADERS)
    if kind == "rest" and spec.get("protocol") == "soap":
        reserved.add("soapaction")
    key_name = None
    if auth == "api_key":
        key_name = api_key_header(spec.get("api_key_header"), reserved)
    elif "api_key_header" in spec:
        raise ValueError
    if spec.get("credential_ref"):
        reserved.add(key_name.lower() if key_name else "authorization")
    return configured_headers(spec.get("headers", {}), reserved)


def _values(form, name):
    values = form.get(name, [])
    if len(values) != 1:
        raise ValueError
    return values[0]



_PROFILE_DEFAULTS = {"HOMELAB_COMMANDER_REST_CONFIG": "rest.json",
                     MCP_CONFIG: "mcp.json"}


def seed_api_profiles(env):
    """Populate only absent REST/MCP defaults in installation-owned state.

    Explicit paths, including disabled settings, remain untouched. Web and
    Core can share the same profiles directory in a combined deployment.
    """
    shared = env.get("HOMELAB_COMMANDER_TARGET_PROFILES_DIR")
    state = env.get("HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR")
    if not shared and not state:
        return
    if not shared:
        Path(state).mkdir(mode=0o700, exist_ok=True)
    directory = Path(shared) if shared else Path(state) / "api-targets"
    directory.mkdir(mode=0o700, exist_ok=True)
    for variable, filename in _PROFILE_DEFAULTS.items():
        path = directory / filename
        if variable in env and env[variable] != str(path):
            continue
        if not path.exists():
            # A complete empty map is published atomically; link() cannot
            # replace an existing file or another process's concurrent seed.
            fd, temp = tempfile.mkstemp(prefix=".api-profile-", dir=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(b"{}\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(temp, path)
                except FileExistsError:
                    pass
            finally:
                os.unlink(temp)
        env[variable] = str(path)


class TargetHeaderEditor:
    def __init__(self, env):
        seed_api_profiles(env)
        self.paths = {kind: Path(env[variable]) for kind, variable in _KEY.items() if env.get(variable)}
        self.lock = Lock()

    def _load(self, kind):
        if kind not in self.paths:
            raise ValueError
        path = self.paths[kind]
        if kind == "fritz":
            load_target_map(str(path))  # Keep the existing provider file requirements.
        else:
            path = path.resolve(strict=True)
        if not path.is_file():
            raise ValueError
        raw = path.read_bytes()
        config = json.loads(raw)
        if not isinstance(config, dict):
            raise ValueError
        return path, raw, config

    def links(self):
        items = []
        for kind in sorted(self.paths):
            _, _, config = self._load(kind)
            for target in sorted(config):
                items.append((kind, target))
        return items

    @staticmethod
    def _display_endpoint(spec):
        url = urlsplit(spec.get("url", ""))
        if url.hostname and url.username is None and url.password is None:
            return f"{url.scheme}://{url.netloc}{url.path}"
        return ""

    def summaries(self):
        items = []
        for kind in sorted(self.paths):
            _, raw, config = self._load(kind)
            for target, spec in sorted(config.items()):
                if not isinstance(spec, dict):
                    raise ValueError
                # Adapters validate URL userinfo/query; never display either.
                endpoint = self._display_endpoint(spec)
                items.append((kind, target, endpoint, hashlib.sha256(raw).hexdigest(),
                              self.result(kind, target, spec)))
        return items

    def _delete(self, form):
        if set(form) != {"intent", "csrf", "kind", "target", "revision"}:
            raise ValueError
        kind, target, revision = (_values(form, name) for name in ("kind", "target", "revision"))
        with self.lock:
            path, raw, config = self._load(kind)
            if revision != hashlib.sha256(raw).hexdigest():
                raise HeaderConflict
            if target not in config:
                raise ValueError
            del config[target]
            self._write_status(kind, target, None)
            _replace(path, raw, (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode())
        return kind, target

    def view(self, kind, target):
        _, old, config = self._load(kind)
        if target not in config or not isinstance(config[target], dict):
            raise ValueError
        spec = config[target]
        return {
            "api_key": spec.get("auth") == "api_key",
            "api_key_header": spec.get("api_key_header") or "",
            "headers": dict(spec.get("headers", {})),
            "revision": hashlib.sha256(old).hexdigest(),
            "url": self._display_endpoint(spec),
            "auth": ("Bearer" if spec.get("auth", "").lower() == "bearer" else
                     spec.get("auth", "Bearer" if spec.get("credential_ref") else "none")),
            "username": spec.get("username", ""),
            "protocol": spec.get("protocol", "rest"),
        }

    def _create(self, form):
        allowed = {"intent", "csrf", "kind", "target", "url", "auth", "credential_ref", "resources", "api_key_header", "protocol"}
        kind = _values(form, "kind")
        if kind == "fritz":
            allowed = {"intent", "csrf", "kind", "target", "url", "username", "credential_ref"}
        if set(form) - allowed:
            raise ValueError
        target, url, ref = (_values(form, name).strip() for name in ("target", "url", "credential_ref"))
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", target):
            raise ValueError("invalid target name")
        spec = {"url": url}
        auth = _values(form, "auth").strip() if kind != "fritz" else None
        if kind == "fritz":
            spec["username"] = _values(form, "username").strip()
            check = fritz_operations
        elif kind == "rest":
            protocol = _values(form, "protocol") if "protocol" in form else "rest"
            if protocol != "rest":
                spec["protocol"] = protocol
            if auth == "none":
                if ref:
                    raise ValueError("auth and credential do not match")
            elif auth not in {"api_key", "Bearer", "token", "home_assistant"} or not ref:
                raise ValueError("auth and credential do not match")
            else:
                spec["auth"] = auth
            spec["resources"] = json.loads(_values(form, "resources"))
            check = configured_rest_providers
        elif kind == "mcp":
            if auth not in {"none", "api_key", "Bearer"} or bool(ref) == (auth == "none"):
                raise ValueError("auth and credential do not match")
            spec["auth"] = "bearer" if auth == "Bearer" else auth
            check = configured_external_mcp
        else:
            raise ValueError("invalid target kind")
        if ref:
            spec["credential_ref"] = ref
        key_name = _values(form, "api_key_header").strip() if "api_key_header" in form else ""
        if key_name:
            if auth != "api_key":
                raise ValueError("header name requires API key authentication")
            spec["api_key_header"] = key_name
        with self.lock:
            path, raw, config = self._load(kind)
            if target in config:
                raise HeaderConflict
            config[target] = spec
            content = (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode()
            # The deployed adapters own endpoint and schema validation. Loading
            # this candidate performs no network request and opens no secret.
            with tempfile.NamedTemporaryFile() as preview:
                preview.write(content)
                preview.flush()
                try:
                    check({_KEY[kind]: preview.name})
                except RestError:
                    raise ValueError("invalid target configuration") from None
            self._write_status(kind, target, None)
            _replace(path, raw, content)
        return kind, target

    def _edit(self, form):
        allowed = {"intent", "csrf", "kind", "target", "revision", "url",
                   "auth", "credential_ref", "resources", "api_key_header", "username", "protocol"}
        if set(form) - allowed:
            raise ValueError
        kind, target, revision, url = (_values(form, name) for name in
                                       ("kind", "target", "revision", "url"))
        auth = _values(form, "auth") if kind != "fritz" else None
        ref = _values(form, "credential_ref").strip()
        with self.lock:
            path, raw, config = self._load(kind)
            if revision != hashlib.sha256(raw).hexdigest():
                raise HeaderConflict
            if target not in config:
                raise ValueError
            spec = dict(config[target])
            spec["url"] = url.strip()
            if kind == "fritz":
                spec["username"] = _values(form, "username").strip()
                if ref:
                    spec["credential_ref"] = ref
                check = fritz_operations
            elif kind in {"rest", "mcp"}:
                if auth not in ({"none", "api_key", "Bearer", "token", "home_assistant"} if kind == "rest" else {"none", "api_key", "Bearer"}):
                    raise ValueError
                if auth == "none":
                    if ref:
                        raise ValueError
                    spec.pop("credential_ref", None)
                elif ref:
                    spec["credential_ref"] = ref
                elif not spec.get("credential_ref") and auth.lower() != str(spec.get("auth", "")).lower():
                    raise ValueError
                if auth == "none" and kind == "rest":
                    spec.pop("auth", None)
                else:
                    spec["auth"] = "bearer" if kind == "mcp" and auth == "Bearer" else auth
                key_name = _values(form, "api_key_header").strip()
                if auth == "api_key":
                    if key_name:
                        spec["api_key_header"] = key_name
                elif key_name:
                    raise ValueError
                else:
                    spec.pop("api_key_header", None)
                if kind == "rest":
                    if "protocol" in form:
                        protocol = _values(form, "protocol")
                        if protocol == "rest":
                            spec.pop("protocol", None)
                        else:
                            spec["protocol"] = protocol
                    resources = _values(form, "resources").strip()
                    if resources:
                        spec["resources"] = json.loads(resources)
                    check = configured_rest_providers
                else:
                    check = configured_external_mcp
            else:
                raise ValueError
            config[target] = spec
            content = (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode()
            with tempfile.NamedTemporaryFile() as preview:
                preview.write(content)
                preview.flush()
                try:
                    check({_KEY[kind]: preview.name})
                except RestError:
                    raise ValueError("invalid target configuration") from None
            _replace(path, raw, content)
        return kind, target

    def _status_file(self, kind):
        return self.paths[kind].resolve().with_name("." + self.paths[kind].name + ".connection.json")

    @staticmethod
    def _spec_digest(spec):
        return hashlib.sha256(json.dumps(spec, sort_keys=True, ensure_ascii=False,
                                         separators=(",", ":")).encode()).hexdigest()

    def result(self, kind, target, spec):
        try:
            item = json.loads(self._status_file(kind).read_text())[target]
            if (item["digest"] == self._spec_digest(spec)
                    and item["status"] in {"connected", "failed", "not-checkable"}
                    and isinstance(item["checked_at"], str)):
                return item["status"], item["checked_at"]
        except (OSError, KeyError, TypeError, ValueError):
            pass
        return "unknown", ""

    def _write_status(self, kind, target, entry):
        # Caller holds the same configuration lock. The data contains only
        # fingerprints and outcomes, never the received response or credentials.
        path = self._status_file(kind)
        try:
            current = json.loads(path.read_text())
            if not isinstance(current, dict):
                current = {}
        except (OSError, ValueError):
            current = {}
        if entry is None:
            if target not in current:
                return
            del current[target]
        else:
            current[target] = entry
        fd, temp = tempfile.mkstemp(prefix=".api-status-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(current, file)
            os.replace(temp, path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def _record_result(self, kind, target, spec, status):
        from datetime import datetime, timezone
        with self.lock:
            _, _, current = self._load(kind)
            if target not in current or self._spec_digest(current[target]) != self._spec_digest(spec):
                return  # Result refers to a superseded or removed target.
            self._write_status(kind, target, {"digest": self._spec_digest(spec), "status": status,
                               "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})

    def _test(self, form):
        if set(form) != {"intent", "csrf", "kind", "target", "revision"}:
            raise ValueError
        kind, target, revision = (_values(form, name) for name in ("kind", "target", "revision"))
        with self.lock:
            _, raw, config = self._load(kind)
            if revision != hashlib.sha256(raw).hexdigest():
                raise HeaderConflict
            if target not in config:
                raise ValueError
            spec = config[target]
            if not isinstance(spec, dict):
                raise ValueError
        # The existing typed provider adapters perform the actual authenticated,
        # bounded read. No unrestricted HTTP probe or write operation is allowed.
        status = "not-checkable"
        try:
            with tempfile.NamedTemporaryFile() as preview:
                preview.write((json.dumps({target: spec}, ensure_ascii=False) + "\n").encode())
                preview.flush()
                if kind == "rest":
                    operations = configured_rest_providers({_KEY[kind]: preview.name})[target].get("read", ())
                    options = [item for item in operations if not item[3] and item[5]({})]
                    options.sort(key=lambda item: (item[0].lower() not in {"health", "status", "info"}, item[0]))
                    if options:
                        result = options[0][2]()
                        if isinstance(result, dict) and 200 <= result.get("status", 0) < 300:
                            status = "connected"
                        else:
                            status = "failed"
                elif kind == "mcp":
                    operations = configured_external_mcp({_KEY[kind]: preview.name})
                    if operations is not None:
                        operations["read"][0][2](target=target)
                        status = "connected"
                elif kind == "fritz":
                    operations = fritz_operations({_KEY[kind]: preview.name})
                    for item in operations["read"]:
                        if item[0] == "events":
                            item[2](target=target, limit=1)
                            status = "connected"
                            break
        except (RestError, OSError, ValueError, TypeError, KeyError):
            status = "failed"
        self._record_result(kind, target, spec, status)
        return kind, target

    def save(self, form):
        if "intent" in form:
            intent = _values(form, "intent")
            if intent == "create":
                return self._create(form)
            if intent == "delete":
                return self._delete(form)
            if intent == "edit":
                return self._edit(form)
            if intent == "test":
                return self._test(form)
            raise ValueError
        if set(form) - _FIELDS:
            raise ValueError
        kind, target, revision = (_values(form, k) for k in ("kind", "target", "revision"))
        if kind == "fritz":  # TR-064 targets don't use the custom HTTP header editor.
            raise ValueError
        key_name = _values(form, "api_key_header") if "api_key_header" in form else None
        headers = {}
        for name, mode, entry, prefix in zip(
            *(form.get(field, ()) for field in ("name", "type", "entry", "prefix")), strict=True,
        ):
            if not name and not entry and not prefix and mode == "value":
                continue
            if name in headers:
                raise ValueError
            if mode == "value" and not prefix and name.lower() not in _SECRET_HEADERS:
                headers[name] = entry
            elif mode == "credential_ref" and entry:
                headers[name] = {"credential_ref": entry, **({"prefix": prefix} if prefix else {})}
            elif mode == "preserve" and not entry and not prefix:
                headers[name] = None  # preserve an old auth literal without echoing it
            else:
                raise ValueError
        with self.lock:
            path, raw, config = self._load(kind)
            if revision != hashlib.sha256(raw).hexdigest():
                raise HeaderConflict
            if target not in config or not isinstance(config[target], dict):
                raise ValueError
            spec = config[target]
            old_headers = spec.get("headers", {})
            for name, entry in tuple(headers.items()):
                if entry is None:
                    if not isinstance(old_headers.get(name), str):
                        raise ValueError
                    headers[name] = old_headers[name]
            spec["headers"] = headers
            if key_name is not None:
                if spec.get("auth") != "api_key":
                    raise ValueError
                if key_name:
                    spec["api_key_header"] = key_name
                else:
                    spec.pop("api_key_header", None)
            _validate_headers(kind, spec)
            _replace(path, raw, (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode())
        return kind, target


def _replace(path, previous, content):
    mode = path.stat()
    fd, temp = tempfile.mkstemp(prefix=".commander-headers-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if (os.fstat(stream.fileno()).st_uid, os.fstat(stream.fileno()).st_gid) != (mode.st_uid, mode.st_gid):
                os.fchown(stream.fileno(), mode.st_uid, mode.st_gid)
            os.fchmod(stream.fileno(), mode.st_mode & 0o777)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if path.read_bytes() != previous:
            raise HeaderConflict
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _row(name="", value="", *, translate=lambda en, de: en):
    mode, entry, prefix = "value", value, ""
    if isinstance(value, dict):
        mode, entry, prefix = "credential_ref", value.get("credential_ref", ""), value.get("prefix", "")
    elif name:
        # Even a custom header may be a secret. Do not reflect stored literals.
        mode, entry = "preserve", ""
    dropdown = "".join(
        f'<option value="{option}"{" selected" if option == mode else ""}>{label}</option>'
        for option, label in (("value", f"{translate('Plain value', 'Normaler Wert')}"), ("credential_ref", f"{translate('Protected reference', 'Geschützter Verweis')}"),
                              ("preserve", f"{translate('Keep existing value', 'Bisherigen Wert behalten')}"))
    )
    return (f'<p><label>{translate("Header name", "Headername")} <input name="name" value="{escape(name)}"></label> '
            f'<label>{translate("Type", "Typ")} <select name="type">{dropdown}</select></label> '
            f'<label>{translate("Value / reference", "Wert / Verweis")} <input name="entry" value="{escape(entry)}"></label> '
            f'<label>{translate("Prefix", "Präfix")} <input name="prefix" value="{escape(prefix)}"></label></p>')


def _protocol_picker(translate, selected="rest"):
    options = "".join(f'<option value="{value}"{" selected" if selected == value else ""}>{label}</option>'
                      for value, label in (("rest", "REST"), ("soap", "SOAP"), ("websocket", "WebSocket")))
    return f'<p><label>{translate("Protocol", "Protokoll")} <select name="protocol">{options}</select></label></p>'


def _protocol_examples(translate):
    return (
        f'<details open><summary>{translate("Operation examples", "Beispiele für Aufrufe")}</summary>'
        '<p>REST</p><pre data-operation-example="rest">{"status":{"method":"GET","path":"/health"}}</pre>'
        '<p>REST multipart/form-data</p><pre>{"upload":{"method":"POST","path":"/files",'
        '"multipart":{"files":["file"]}}}</pre>'
        '<p>SOAP 1.1</p><pre data-operation-example="soap">{"status":{"mode":"read","namespace":"urn:example",'
        '"operation":"GetStatus","action":"urn:example#GetStatus"}}</pre>'
        '<p>WebSocket</p><pre data-operation-example="websocket">{"status":{"mode":"read","message":{"type":"get_states","id":1}}}</pre>'
        f'<p>{translate("For Home Assistant, use its WebSocket URL and Home Assistant authentication.", "Für Home Assistant die WebSocket-URL und Home-Assistant-Anmeldung nutzen.")}</p></details>')


_CREATE_TYPES = (
    ("rest", "rest", "REST", "REST"),
    ("soap", "rest", "SOAP", "SOAP"),
    ("websocket", "rest", "WebSocket", "WebSocket"),
    ("fritz", "fritz", "FRITZ!Box (TR-064)", "FRITZ!Box (TR-064)"),
    ("mcp", "mcp", "External MCP", "Externes MCP"),
)
_CREATE_SAMPLES = {
    "rest": '{"status":{"method":"GET","path":"/health"}}',
    "soap": '{"status":{"mode":"read","namespace":"urn:example","operation":"GetStatus","action":"urn:example#GetStatus"}}',
    "websocket": '{"status":{"mode":"read","message":{"type":"get_states","id":1}}}',
}


def _create_types(editor, kinds):
    available = set(editor.paths) if kinds is None else set(editor.paths) & set(kinds)
    return {key: (kind, en, de) for key, kind, en, de in _CREATE_TYPES if kind in available}


def _create_forms(editor, csrf, translate, *, kinds=None, path='/operator/headers', selected_protocol="rest"):

    forms = []
    for kind in sorted(set(editor.paths) if kinds is None else set(editor.paths) & set(kinds)):
        if kind == "fritz":
            forms.append(f'<section><h2>{translate("Add FRITZ!Box (TR-064)", "FRITZ!Box hinzufügen (TR-064)")}</h2>'
                         f'<form method="post" action="{path}">'
                         f'<input type="hidden" name="csrf" value="{escape(csrf)}">'
                         '<input type="hidden" name="kind" value="fritz">'
                         '<input type="hidden" name="intent" value="create">'
                         f'<p><label>{translate("Target name", "Zielname")} <input name="target" required placeholder="mesh-master"></label></p>'
                         f'<p><label>{translate("Address with port", "Adresse mit Port")} '
                         '<input type="url" name="url" required placeholder="http://192.0.2.1:49000"></label></p>'
                         f'<p><label>{translate("FRITZ!Box username", "FRITZ!Box-Benutzername")} <input name="username" required></label></p>'
                         f'<p><label>{translate("Existing credential reference", "Vorhandener Zugangsschlüssel-Verweis")} '
                         '<input name="credential_ref" required autocomplete="off"></label></p>'
                         f'<p>{translate("Enter the reference, not the password.", "Den Verweis eingeben, nicht das Kennwort.")}</p>'
                         f'<button type="submit">{translate("Add target", "Ziel anlegen")}</button></form></section>')
            continue
        auth = f'<option value="none">{translate("No authentication", "Ohne Anmeldung")}</option><option value="api_key">{translate("API key", "API-Schlüssel")}</option><option value="Bearer">Bearer</option>'
        resources = ""
        protocol = ""
        if kind == "rest":
            auth += '<option value="token">Token</option><option value="home_assistant">Home Assistant (WebSocket)</option>'
            protocol = _protocol_picker(translate, selected_protocol)
            resources = (f'<p>{translate("The initial operations match the selected protocol. Adapt them to your service.", "Die vorbelegten Aufrufe passen zum gewählten Protokoll. An den Dienst anpassen.")}</p>'
                         f'<p><label>{translate("API operations (JSON)", "API-Aufrufe (JSON)")} <textarea name="resources" required rows="5">'
                         f'{escape(_CREATE_SAMPLES[selected_protocol], quote=False)}</textarea></label></p>'
                         f'<button type="button" hidden data-use-operation-example>{translate("Replace operations with selected sample", "Aufrufe durch gewähltes Beispiel ersetzen")}</button>' + _protocol_examples(translate))
        label = {"rest": "REST", "soap": "SOAP", "websocket": "WebSocket"}[selected_protocol] if kind == "rest" else translate(*_LABEL[kind])
        forms.append(f'<section><h2>{label}{translate(" setup", " hinzufügen")}</h2>'
                     f'<form method="post" action="{path}">'
                     f'<input type="hidden" name="csrf" value="{escape(csrf)}">'
                     f'<input type="hidden" name="kind" value="{escape(kind)}">'
                     '<input type="hidden" name="intent" value="create">'
                     f'<p><label>{translate("Target name", "Zielname")} <input name="target" required placeholder="mein-dienst"></label></p>'
                     '<p><label>URL <input type="url" name="url" required placeholder="https://dienst.example"></label></p>'
                     f'{protocol}<p><label>{translate("Authentication", "Anmeldung")} <select name="auth">{auth}</select></label></p>'
                     f'<p><label>{translate("Protected credential reference", "Geschützter Schlüsselverweis")} <input name="credential_ref" autocomplete="off"></label></p>'
                     f'<p><label>{translate("API key header name", "Headername für API-Schlüssel")} <input name="api_key_header" '
                     'placeholder="X-API-KEY"></label></p>'
                     f'{resources}<button type="submit">{translate("Add target", "Ziel anlegen")}</button></form></section>')
    return "".join(forms)


def _hidden_fields(fields):
    return "".join(f'<input type="hidden" name="{name}" value="{escape(value)}">'
                   for name, value in fields)


def _edit_form(kind, target, csrf, view, translate, *, path='/operator/headers'):
    hidden = _hidden_fields((("kind", kind), ("target", target), ("csrf", csrf),
                             ("revision", view["revision"]), ("intent", "edit")))
    common = (f'<p><label>URL <input type="url" name="url" value="{escape(view["url"])}" required></label></p>'
              f'<p><label>{translate("Protected credential reference (blank keeps existing)", "Geschützter Zugangsschlüssel-Verweis (leer behält bisherigen)")} '
              '<input name="credential_ref" autocomplete="off"></label></p>')
    if kind == "fritz":
        extra = (f'<p><label>{translate("FRITZ!Box username", "FRITZ!Box-Benutzername")} '
                 f'<input name="username" value="{escape(view["username"])}" required></label></p>')
    else:
        choices = [("none", translate("No authentication", "Ohne Anmeldung")),
                   ("api_key", translate("API key", "API-Schlüssel")), ("Bearer", "Bearer")]
        if kind == "rest":
            choices.extend((("token", "Token"), ("home_assistant", "Home Assistant (WebSocket)")))
        auth = "".join(f'<option value="{value}"{" selected" if value == view["auth"] else ""}>{label}</option>'
                       for value, label in choices)
        extra = (f'<p><label>{translate("Authentication", "Anmeldung")} <select name="auth">{auth}</select></label></p>'
                 f'<p><label>{translate("API key header name (only for API key auth)", "Headername (nur API-Schlüssel)")} '
                 f'<input name="api_key_header" value="{escape(view["api_key_header"])}" placeholder="X-API-KEY"></label></p>')
        if kind == "rest":
            extra += (_protocol_picker(translate, view["protocol"]) + f'<p><label>{translate("Replacement API operations (JSON; blank keeps existing)", "Neue API-Aufrufe (JSON; leer behält bisherige)")} '
                      '<textarea name="resources" rows="5"></textarea></label></p>' + _protocol_examples(translate))
    return (f'<section><h2>{translate("Edit target", "Ziel bearbeiten")} · {escape(target)}</h2>'
            f'<form method="post" action="{path}">{hidden}{common}{extra}'
            f'<button type="submit">{translate("Save target", "Ziel speichern")}</button></form></section>')


def _target_rows(items, csrf, translate, *, path='/operator/headers', editor=None):
    labels = {"unknown": translate("Not tested", "Nicht geprüft"),
              "connected": translate("Connection verified", "Verbindung bestätigt"),
              "failed": translate("Connection not confirmed", "Verbindung nicht bestätigt"),
              "not-checkable": translate("No suitable read operation", "Kein geeigneter Leseaufruf")}
    rows = []
    for kind, target, endpoint, revision, result in items:
        fields = _hidden_fields((("kind", kind), ("target", target), ("revision", revision), ("csrf", csrf)))
        edit = escape(urlencode({"kind": kind, "target": target}))
        status, stamp = result
        evidence = escape(labels.get(status, labels["unknown"]))
        if stamp:
            evidence += f' · <time data-local-time datetime="{escape(stamp)}">{escape(stamp)}</time>'
        label = translate(*_LABEL[kind])
        if kind == "rest" and editor is not None:
            label = {"rest": "REST", "soap": "SOAP", "websocket": "WebSocket"}[editor.view(kind, target)["protocol"]]
        rows.append(f'<li class="api-target-row"><strong>{escape(target)}</strong> · {label}'
                    f'<div>{escape(endpoint)}</div><div>{evidence}</div>'
                    '<div class="api-target-actions">'
                    f'<form method="post" action="{path}">{fields}'
                    f'<button name="intent" value="test">{translate("Test", "Testen")}</button></form>'
                    f'<a href="{path}?{edit}">{translate("Edit", "Bearbeiten")}</a>'
                    f'<form method="post" action="{path}">{fields}'
                    f'<button class="danger-button" name="intent" value="delete">{translate("Delete", "Löschen")}</button></form>'
                    '</div></li>')
    return "".join(rows)


def render_headers(editor, csrf, kind=None, target=None, *, create=None, saved=False, translate=lambda en, de: en, language="en", languages="", layout=None, kinds=None, path="/operator/headers", title=None):
    items = [item for item in editor.summaries() if kinds is None or item[0] in kinds]
    if kind is not None and kinds is not None and kind not in kinds:
        raise ValueError("Target kind does not belong to this connection view")
    rows = _target_rows(items, csrf, translate, path=path, editor=editor)
    choices = _create_types(editor, kinds)
    if create is not None and create != "choose" and create not in choices:
        raise ValueError("Target type does not belong to this connection view")
    if create is None or create == "choose":
        links = "".join(
            f'<li><a href="{path}?new={escape(key)}">{translate(en, de)}</a></li>'
            for key, (_, en, de) in choices.items()
        )
        open_attr = " open" if create == "choose" else ""
        forms = (f'<details id="new-target"{open_attr}><summary>{translate("+ Add target", "+ Ziel hinzufügen")}</summary>'
                 f'<p>{translate("Choose connection type", "Verbindungstyp auswählen")}</p>'
                 f'<ul class="api-target-type-list">{links}</ul></details>')
    else:
        selected_kind = choices[create][0]
        protocol = create if selected_kind == "rest" else "rest"
        forms = (f'<details id="new-target" open><summary>{translate("+ Add target", "+ Ziel hinzufügen")}</summary>'
                 f'<p><a href="{path}?new=choose">{translate("Change connection type", "Verbindungstyp wechseln")}</a></p>'
                 f'{_create_forms(editor, csrf, translate, kinds={selected_kind}, path=path, selected_protocol=protocol)}</details>')
    if kind is not None and target is not None:
        # A successful deletion redirects here in older Web entry points.
        # Unknown direct links still fail unless just returned from a save.
        if (kind, target) in {(item[0], item[1]) for item in items} or not saved:
            view = editor.view(kind, target)
            forms = _edit_form(kind, target, csrf, view, translate, path=path)
            if kind == "fritz" and saved:
                forms += (f'<p>{translate("Restart the Thelyn Core to load this target.", "Thelyn Core neu starten, um das Ziel einzulesen.")}</p>')
            if kind != "fritz":
                key = (f'<p><label>{translate("API key header name", "API-Key-Headername")} <input name="api_key_header" placeholder="X-API-KEY" '
                       f'value="{escape(view["api_key_header"])}"></label></p>' if view["api_key"] else "")
                hidden = _hidden_fields((("kind", kind), ("target", target), ("csrf", csrf), ("revision", view["revision"])))
                headers = "".join(_row(name, value, translate=translate) for name, value in view["headers"].items()) + _row(translate=translate) * 3
                forms += (f'<section><h2>{translate("Request headers", "Anfrage-Header")}</h2>'
                          f'<p>{translate("Existing literal header values stay hidden. For secrets, enter a protected credential reference. ", "Bisherige Headerwerte bleiben verborgen. Für geheime Werte einen geschützten Credential-Verweis eingeben. ")}'
                          f'{translate("To remove a header, clear its name and value and select Plain value.", "Zum Entfernen Name und Wert leeren und „Normaler Wert“ auswählen.")}</p>'
                          f'<form method="post" action="{path}">{hidden}{key}{headers}'
                          f'<button type="submit">{translate("Save headers", "Header speichern")}</button></form></section>')
            forms += f'<p><a href="{path}">{translate("Back to targets", "Zurück zu Zielen")}</a></p>'
    title = title or translate("API Targets", "API-Ziele")
    content = ((f"<p>{translate('Saved. Reload the Core/session catalog to use changed targets.', 'Gespeichert. Core/Sitzungskatalog für geänderte Ziele neu laden.')}</p>" if saved else "")
               + (f'<ul class="api-target-list">{rows}</ul>' if rows else f"<p>{translate('No targets configured.', 'Keine Ziele konfiguriert.')}</p>")
               + forms)
    if layout is not None:
        return layout(title, content)
    return (f'<!doctype html><html lang="{language}"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>'
            f'<link rel="stylesheet" href="/style.css"><main><a href="/">{translate("Overview", "Übersicht")}</a>{languages}'
            f'<h1>{title}</h1>{content}</main></html>')
