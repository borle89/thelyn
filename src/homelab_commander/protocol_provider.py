"""Named SOAP and WebSocket operations in the shared HTTP API catalog."""
from __future__ import annotations

import json
import re
from time import monotonic
from xml.etree import ElementTree as ET
from urllib.request import Request, build_opener
from urllib.error import HTTPError

from .credentials import resolve_token
from .http_headers import resolve_headers

_XML_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_MAX = 1024 * 1024
_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"


def _header_values(credential, auth, extra_headers, key_header):
    values, secrets = resolve_headers(extra_headers, resolve_token)
    if credential and auth != "home_assistant":
        header = key_header if auth == "api_key" else "Authorization"
        prefix = "" if auth == "api_key" else f"{auth} "
        auth_values, auth_secrets = resolve_headers({header: (credential, prefix)}, resolve_token)
        values.update(auth_values)
        secrets.extend(auth_secrets)
    return values, secrets


def protocol_operation(protocol, base, credential, auth, resource, entry, extra_headers, key_header):
    # Reuse the same result and policy contract as REST.
    from .rest_provider import RestError, _NoRedirect, _contains, _name
    if not _name(resource) or not isinstance(entry, dict):
        raise ValueError
    mode = entry.get("mode", "write")
    parameters = entry.get("parameters", [])
    description = entry.get("description", f"{protocol} configured resource {resource}.")
    if (mode not in ("read", "write") or not isinstance(description, str)
            or not isinstance(parameters, list) or not all(isinstance(p, str) and _XML_NAME.fullmatch(p) for p in parameters)
            or len(set(parameters)) != len(parameters)):
        raise ValueError

    if protocol == "soap":
        if set(entry) - {"mode", "description", "parameters", "namespace", "action", "operation"}:
            raise ValueError
        namespace = entry["namespace"]
        operation = entry["operation"]
        action = entry["action"]
        if (not isinstance(namespace, str) or not namespace or any(ord(c) < 32 for c in namespace)
                or not isinstance(operation, str) or not _XML_NAME.fullmatch(operation)
                or not isinstance(action, str) or not action or '"' in action
                or any(ord(c) < 32 or ord(c) > 126 for c in action)):
            raise ValueError
    else:
        if set(entry) - {"mode", "description", "parameters", "message", "response_count"}:
            raise ValueError
        message = entry.get("message")
        response_count = entry.get("response_count", 1)
        if (message is not None and not isinstance(message, dict)
                or message is None and parameters
                or message is not None and set(parameters) & set(message)
                or type(response_count) is not int or not 1 <= response_count <= 10):
            raise ValueError
        # The configured message is static except for explicitly named fields.
        if len(json.dumps(message, allow_nan=False).encode()) > _MAX:
            raise ValueError

    required = ({"parameters": {"type": "object", "additionalProperties": False,
                                "properties": {p: ({"type": "string"} if protocol == "soap" else {})
                                               for p in parameters}, "required": parameters}} if parameters else {})

    def validate(args):
        if not isinstance(args, dict) or set(args) != set(required):
            return False
        values = args.get("parameters", {})
        return (isinstance(values, dict) and set(values) == set(parameters)
                and (protocol != "soap" or all(isinstance(v, str) for v in values.values())))

    def invoke(**kwargs):
        try:
            headers, secrets = _header_values(credential, auth, extra_headers, key_header)
            values = kwargs.get("parameters", {})
            if protocol == "soap":
                envelope = ET.Element(f"{{{_SOAP}}}Envelope")
                body = ET.SubElement(envelope, f"{{{_SOAP}}}Body")
                operation_element = ET.SubElement(body, f"{{{namespace}}}{operation}")
                for parameter in parameters:
                    ET.SubElement(operation_element, parameter).text = values[parameter]
                raw = ET.tostring(envelope, encoding="utf-8", xml_declaration=True)
                if len(raw) > _MAX:
                    raise ValueError
                headers.update({"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{action}"'})
                with build_opener(_NoRedirect()).open(Request(base, data=raw, headers=headers, method="POST"),
                                                       timeout=10) as response:
                    output = response.read(_MAX + 1)
                    status = response.status
                if len(output) > _MAX:
                    raise ValueError
                root = ET.fromstring(output)
                if root.find(f".//{{{_SOAP}}}Fault") is not None:
                    raise ValueError
                decoded = [item for child in root.iter() for item in (child.text, child.tail, *child.attrib.values()) if item]
                if any(_contains(decoded, token) for token in secrets if token):
                    raise ValueError
                result = {"status": status, "xml": ET.tostring(root, encoding="unicode")}
            else:
                from websockets.sync.client import connect
                if auth == "home_assistant":
                    token = resolve_token(credential)
                    secrets.append(token)
                with connect(base, additional_headers=headers, proxy=None,
                             open_timeout=10, close_timeout=2, max_size=_MAX) as socket:
                    if auth == "home_assistant":
                        if json.loads(socket.recv(timeout=10)).get("type") != "auth_required":
                            raise ValueError
                        socket.send(json.dumps({"type": "auth", "access_token": token}))
                        if json.loads(socket.recv(timeout=10)).get("type") != "auth_ok":
                            raise ValueError
                    if message is not None:
                        data = json.dumps({**message, **values}, allow_nan=False)
                        if len(data.encode()) > _MAX:
                            raise ValueError
                        socket.send(data)
                    messages = []
                    total = 0
                    deadline = monotonic() + 10
                    for _ in range(response_count):
                        frame = socket.recv(timeout=max(0, deadline - monotonic()))
                        if not isinstance(frame, str):
                            raise ValueError
                        total += len(frame.encode())
                        if total > _MAX:
                            raise ValueError
                        try:
                            messages.append(json.loads(frame))
                        except ValueError:
                            messages.append(frame)
                result = {"messages": messages}
            if any(_contains(result, token) for token in secrets if token):
                raise ValueError
            return result
        except HTTPError as exc:
            code = ("-t/API/003" if exc.code == 429 else "-t/API/004" if exc.code == 503
                    else "-t/API/001" if 400 <= exc.code < 500 else None)
            raise RestError(f"{protocol} request failed or response not confirmed", error_code=code) from None
        except Exception:
            raise RestError(f"{protocol} request failed or response not confirmed") from None

    return mode, (resource, description, invoke, required, {}, validate)

