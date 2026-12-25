"""Read-only TR-064 operations for explicitly configured FRITZ! targets."""

import os
import re
from collections.abc import Mapping
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPDigestAuthHandler, HTTPPasswordMgrWithDefaultRealm, HTTPRedirectHandler,
    ProxyHandler, Request, build_opener,
)
from xml.etree import ElementTree as ET

from .credentials import resolve_token
from .rest_provider import RestError
from .targets import TargetConfigError, load_target_map

ENV = "HOMELAB_COMMANDER_FRITZ_TARGETS_CONFIG"
_MAX = 2 * 1024 * 1024
_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
_AVM = "urn:dslforum-org:service:"
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_SERVICE_TYPE = re.compile(r"urn:[A-Za-z0-9_.-]+:service:[A-Za-z0-9_.-]+:[0-9]+")
_SENSITIVE = re.compile(r"password|passphrase|presharedkey|pre-shared-key|wepkey|securitykey|sessionid|authorization|wlanpsk|secret|pin(?:code)?$", re.I)
_SID = re.compile(r"([?&](?:sid|token|key|password)=)[^&\s]+", re.I)
_ACTIONS = {
    "events": ("deviceinfo", "DeviceInfo", "GetDeviceLog"),
    "mesh": ("hosts", "Hosts", "X_AVM-DE_GetMeshListPath"),
    "wifi": ("wlanconfig", "WLANConfiguration", "X_AVM-DE_GetWLANConnectionInfo"),
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _xml(raw):
    text = raw.decode("utf-8-sig")
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError
    return ET.fromstring(text)


def _read(opener, request):
    with opener.open(request, timeout=5) as response:
        raw = response.read(_MAX + 1)
    if len(raw) > _MAX:
        raise ValueError
    return raw


def _route(path):
    if (not path.startswith("/") or path.startswith("//") or "\\" in path
            or any(ord(char) <= 32 or ord(char) == 127 for char in path)):
        raise ValueError
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc or parsed.fragment:
        raise ValueError
    return path


def _session(spec):
    try:
        secret = resolve_token(spec["credential_ref"])
    except (OSError, ValueError, RuntimeError):
        raise RestError("FRITZ!Box credential unavailable") from None
    origin = spec["url"]
    auth = HTTPPasswordMgrWithDefaultRealm()
    auth.add_password(None, origin, spec["username"], secret)
    opener = build_opener(ProxyHandler({}), _NoRedirect(), HTTPDigestAuthHandler(auth))
    return origin, opener, secret


def _soap(opener, origin, path, ns, name, arguments, secrets):
    soap = ET.Element(f"{{{_SOAP}}}Envelope")
    body = ET.SubElement(soap, f"{{{_SOAP}}}Body")
    rpc = ET.SubElement(body, f"{{{ns}}}{name}")
    for key, value in arguments.items():
        ET.SubElement(rpc, key).text = value
    payload = ET.tostring(soap, encoding="utf-8")
    if len(payload) > _MAX:
        raise ValueError
    request = Request(origin + _route(path), data=payload,
                      headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{ns}#{name}"'},
                      method="POST")
    node = _xml(_read(opener, request)).find(f"{{{_SOAP}}}Body/{{{ns}}}{name}Response")
    if node is None:
        raise ValueError
    fields = {child.tag.split("}")[-1]: child.text or "" for child in node}
    if any(secret and secret in value for secret in secrets for value in fields.values()):
        raise ValueError
    return fields


def _call(spec, action, radio=None, limit=50):
    origin, opener, secret = _session(spec)
    try:
        control, service, name = _ACTIONS[action]
        ns = _AVM + service + ":1"
        path = "/upnp/control/" + control + (str(radio) if radio else "")
        fields = _soap(opener, origin, path, ns, name, {}, (secret,))
        if action == "events":
            lines = fields["NewDeviceLog"].splitlines()
            return {"lines": lines[:limit], "truncated": len(lines) > limit}
        if action == "mesh":
            path = next(value for key, value in fields.items() if key.endswith("MeshListPath"))
            import json

            raw = _read(opener, Request(origin + _route(path), headers={"Accept": "application/json"}))
            if secret.encode("utf-8") in raw:
                raise ValueError
            result = json.loads(raw)
            if not isinstance(result, (dict, list)):
                raise ValueError
            from .rest_provider import _contains

            if _contains(result, secret):
                raise ValueError
            return {"mesh": result}
        return {"radio": radio, "connection": fields}
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise RestError("FRITZ!Box authentication or access rejected") from None
        raise RestError("FRITZ!Box request rejected") from None
    except (OSError, URLError, HTTPException, ValueError, KeyError, StopIteration, ET.ParseError, RecursionError):
        raise RestError("FRITZ!Box response unavailable or invalid") from None


def _services(opener, origin):
    root = _xml(_read(opener, Request(origin + "/tr64desc.xml")))
    services = {}
    for node in root.findall(".//{*}service"):
        service = node.findtext("{*}serviceId")
        kind = node.findtext("{*}serviceType")
        if not service or not kind or not _SERVICE_TYPE.fullmatch(kind):
            continue
        if service in services:
            raise ValueError
        services[service] = (kind, node.findtext("{*}SCPDURL"), node.findtext("{*}controlURL"))
    return services


def _actions(opener, origin, scpd):
    root = _xml(_read(opener, Request(origin + _route(scpd))))
    types = {s.findtext("{*}name"): s.findtext("{*}dataType")
             for s in root.findall("./{*}serviceStateTable/{*}stateVariable")}
    result = {}
    for node in root.findall("./{*}actionList/{*}action"):
        action = node.findtext("{*}name")
        if not action or not _IDENTIFIER.fullmatch(action) or action in result:
            raise ValueError
        inputs, outputs = {}, {}
        for arg in node.findall("./{*}argumentList/{*}argument"):
            name = arg.findtext("{*}name")
            direction = arg.findtext("{*}direction")
            if not name or not _IDENTIFIER.fullmatch(name) or direction not in ("in", "out"):
                raise ValueError
            parameters = inputs if direction == "in" else outputs
            if name in parameters:
                raise ValueError
            parameters[name] = types.get(arg.findtext("{*}relatedStateVariable")) or "string"
        result[action] = (inputs, outputs)
    return result


def _scalar(value):
    if type(value) is bool:
        return "1" if value else "0"
    if type(value) is int or (type(value) is float and abs(value) != float("inf") and value == value):
        return str(value)
    if isinstance(value, str) and not any(ord(c) < 32 and c not in "\n\r\t" for c in value):
        return value
    raise ValueError


def _catalog(spec, service=None):
    origin, opener, _ = _session(spec)
    try:
        services = _services(opener, origin)
        if service is None:
            return {"services": [{"id": name, "type": entry[0]} for name, entry in sorted(services.items())]}
        service_type, scpd, _ = services[service]
        return {"service": service, "type": service_type, "actions": [
            {"name": name, "inputs": inputs, "outputs": outputs}
            for name, (inputs, outputs) in sorted(_actions(opener, origin, scpd).items())
        ]}
    except (OSError, HTTPException, TypeError, AttributeError, ValueError, KeyError, ET.ParseError):
        raise RestError("FRITZ!Box service description unavailable or invalid") from None


def _invoke(spec, service, action, arguments, credential_refs):
    origin, opener, secret = _session(spec)
    try:
        kind, scpd, control = _services(opener, origin)[service]
        inputs, outputs = _actions(opener, origin, scpd)[action]
        if set(arguments) & set(credential_refs) or set(arguments) | set(credential_refs) != set(inputs):
            raise RestError("FRITZ!Box arguments do not match the advertised action")
        resolved = {key: resolve_token(ref) for key, ref in credential_refs.items()}
        supplied = {key: _scalar(resolved[key] if key in resolved else arguments[key]) for key in inputs}
        fields = _soap(opener, origin, control, kind, action, supplied, (secret, *resolved.values()))
        return {"service": service, "action": action, "result": {
            key: "[redacted]" if _SENSITIVE.search(key) else _SID.sub(r"\1[redacted]", value)
            for key, value in fields.items() if key in outputs
        }}
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise RestError("FRITZ!Box authentication or access rejected") from None
        raise RestError("FRITZ!Box operation not confirmed") from None
    except (OSError, HTTPException, TypeError, AttributeError, ValueError, KeyError, RuntimeError, ET.ParseError):
        raise RestError("FRITZ!Box operation not confirmed") from None


def _origin(url):
    if not isinstance(url, str) or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise ValueError
    part = urlsplit(url)
    if (part.scheme not in ("http", "https") or not part.hostname
            or part.username is not None or part.password is not None
            or part.query or part.fragment or part.path not in ("", "/")
            or "\\" in part.netloc or "%" in part.netloc):
        raise ValueError
    if part.port is None or part.port == 0:
        raise ValueError
    return f"{part.scheme}://{part.netloc}"


def fritz_operations(environ: Mapping | None = None):
    env = os.environ if environ is None else environ
    source = env.get(ENV)
    if not source:
        return None
    try:
        targets = load_target_map(source)
        for spec in targets.values():
            if set(spec) != {"url", "username", "credential_ref"}:
                raise ValueError
            for key in ("username", "credential_ref"):
                if not isinstance(spec[key], str) or not spec[key].strip() or any(
                    ord(c) < 32 or ord(c) == 127 for c in spec[key]
                ):
                    raise ValueError
            spec["url"] = _origin(spec["url"])
    except (TargetConfigError, ValueError):
        raise RestError("invalid FRITZ!Box target configuration") from None
    if not targets:
        return None

    target = {"target": {"type": "string", "enum": sorted(targets)}}

    def valid(args, optional=None):
        if not isinstance(args, dict) or not isinstance(args.get("target"), str) or args["target"] not in targets:
            return False
        return set(args) == {"target"} or (optional is not None and set(args) == {"target", optional}
                                           and type(args[optional]) is int and 1 <= args[optional] <= 200)

    def mesh(target):
        return _call(targets[target], "mesh")

    def events(target, limit=50):
        return _call(targets[target], "events", limit=limit)

    def wifi(target, radio):
        return _call(targets[target], "wifi", radio=radio)

    def valid_radio(args):
        return (valid(args, "radio") and "radio" in args and args["radio"] <= 3)

    def catalog(target, service=None):
        return _catalog(targets[target], service)

    def invoke(target, service, action, arguments=None, credential_refs=None):
        return _invoke(targets[target], service, action, arguments or {}, credential_refs or {})

    strings = {"type": "string", "minLength": 1}

    def valid_catalog(args):
        return (set(args) <= {"target", "service"} and valid({"target": args.get("target")})
                and ("service" not in args or isinstance(args["service"], str) and bool(args["service"])))

    def valid_invoke(args):
        refs = args.get("credential_refs", {})
        return ({"target", "service", "action"} <= set(args) <=
                {"target", "service", "action", "arguments", "credential_refs"}
                and valid_catalog({k: args[k] for k in ("target", "service")})
                and isinstance(args["action"], str) and bool(_IDENTIFIER.fullmatch(args["action"]))
                and isinstance(args.get("arguments", {}), dict)
                and isinstance(refs, dict) and all(isinstance(v, str) and v for v in refs.values()))

    return {"read": (
        ("catalog", "List advertised TR-064 services, or the actions and arguments of one service.",
         catalog, target, {"service": strings}, valid_catalog),
        ("events", "Read recent FRITZ!Box event log lines.", events, target,
         {"limit": {"type": "integer", "minimum": 1, "maximum": 200}}, lambda args: valid(args, "limit")),
        ("mesh", "Read FRITZ!Box Mesh topology.", mesh, target, {}, valid),
        ("wifi", "Read AVM WLAN connection info for a numbered radio.", wifi,
         {**target, "radio": {"type": "integer", "minimum": 1, "maximum": 3}}, {}, valid_radio),
    ), "write": (
        ("call", "Invoke an advertised TR-064 action. It may change the router.",
         invoke, {**target, "service": strings, "action": strings},
         {"arguments": {"type": "object"}, "credential_refs": {"type": "object"}},
         valid_invoke),
    )}
