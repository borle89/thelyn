"""Bounded manual DNS checks for named, operator-configured resolver chains."""
from __future__ import annotations

import ipaddress
import json
from pathlib import Path
import re
import secrets
import socket
import struct
import time

from .proxmox import _private_file
from .diagnosis_targets import observation

CONFIG = "HOMELAB_COMMANDER_TRIAGE_DNS_CONFIG"
_TIMEOUT = 2.0
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_TYPES = {"A": 1, "AAAA": 28}


def _domain(value):
    if not isinstance(value, str) or not value:
        raise ValueError
    labels = value.rstrip(".").split(".")
    if not all(_LABEL.fullmatch(label) for label in labels) or sum(len(label)+1 for label in labels) > 254:
        raise ValueError
    return tuple(label.lower().encode("ascii") for label in labels)


def _resolver(value):
    if not isinstance(value, dict) or set(value) - {"address", "port"}:
        raise ValueError
    if not isinstance(value.get("address"), str):
        raise ValueError
    address = ipaddress.ip_address(value["address"])
    port = value.get("port", 53)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError
    return str(address), port, socket.AF_INET if address.version == 4 else socket.AF_INET6


def configured_chains(env):
    path = env.get(CONFIG)
    if not path:
        return {}
    raw = json.loads(_private_file(Path(path), 65536))
    if not isinstance(raw, dict) or set(raw) != {"chains"} or not isinstance(raw["chains"], dict):
        raise ValueError("Invalid manual DNS chain configuration")
    answer = {}
    try:
        for name, cfg in raw["chains"].items():
            if not _NAME.fullmatch(name) or not isinstance(cfg, dict) or set(cfg) - {
                    "query", "type", "client_resolver", "upstream_resolver", "expected_address"}:
                raise ValueError
            kind = cfg.get("type", "A")
            query = _domain(cfg["query"])
            qtype = _TYPES[kind]
            expected = cfg.get("expected_address")
            if expected is not None:
                if not isinstance(expected, str):
                    raise ValueError
                addr = ipaddress.ip_address(expected)
                if addr.version != (4 if kind == "A" else 6):
                    raise ValueError
                expected = addr.packed
            answer[name] = (query, qtype, _resolver(cfg["client_resolver"]),
                            _resolver(cfg["upstream_resolver"]), expected)
    except (ValueError, KeyError, TypeError):
        raise ValueError("Invalid manual DNS chain configuration") from None
    return answer


def _name(data, start):
    labels, pos, end, seen = [], start, None, set()
    for _ in range(128):
        if pos >= len(data) or pos in seen:
            raise ValueError
        seen.add(pos)
        size = data[pos]
        pos += 1
        if size == 0:
            return tuple(labels), end if end is not None else pos
        if size & 0xC0 == 0xC0:
            if pos >= len(data):
                raise ValueError
            end = end if end is not None else pos+1
            pos = ((size & 0x3F) << 8) | data[pos]
        elif size > 63 or pos+size > len(data):
            raise ValueError
        else:
            labels.append(data[pos:pos+size].lower())
            pos += size
    raise ValueError


def _header(data, ident, query, qtype):
    if len(data) < 12:
        raise ValueError
    got, flags, questions, answers, _, _ = struct.unpack_from("!6H", data)
    if got != ident or not flags & 0x8000 or flags & 0x7800 or questions != 1:
        raise ValueError
    question, pos = _name(data, 12)
    if question != query or pos+4 > len(data) or struct.unpack_from("!HH", data, pos) != (qtype, 1):
        raise ValueError
    return flags, answers, pos+4


def _response(data, ident, query, qtype):
    flags, count, pos = _header(data, ident, query, qtype)
    if flags & 0x0200:
        raise ValueError
    rcode = flags & 15
    values = []
    for _ in range(count):
        owner, pos = _name(data, pos)
        if pos+10 > len(data):
            raise ValueError
        kind, cls, _, length = struct.unpack_from("!HHIH", data, pos)
        pos += 10
        if pos+length > len(data):
            raise ValueError
        if owner == query and kind == qtype and cls == 1 and length == (4 if qtype == 1 else 16):
            values.append(data[pos:pos+length])
        pos += length
    return rcode, values


def _remaining(deadline):
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _receive_exact(conn, size, deadline):
    parts = bytearray()
    while len(parts) < size:
        conn.settimeout(_remaining(deadline))
        data = conn.recv(size-len(parts))
        if not data:
            raise EOFError
        parts.extend(data)
    return bytes(parts)


def _probe(resolver, query, qtype, expected, label):
    from .web_progress import step
    step(label)
    address, port, family = resolver
    ident = secrets.randbits(16)
    request = (struct.pack("!6H", ident, 0x0100, 1, 0, 0, 0) +
               b"".join(bytes([len(part)]) + part for part in query) + b"\x00" +
               struct.pack("!HH", qtype, 1))
    deadline = time.monotonic() + _TIMEOUT
    protocol = "udp"
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as conn:
            conn.settimeout(_remaining(deadline))
            conn.connect((address, port))
            conn.sendall(request)
            conn.settimeout(_remaining(deadline))
            data = conn.recv(65535)
        flags, _, _ = _header(data, ident, query, qtype)
        if flags & 0x0200:
            protocol = "tcp"
            with socket.socket(family, socket.SOCK_STREAM) as conn:
                conn.settimeout(_remaining(deadline))
                conn.connect((address, port))
                conn.settimeout(_remaining(deadline))
                conn.sendall(struct.pack("!H", len(request)) + request)
                size = struct.unpack("!H", _receive_exact(conn, 2, deadline))[0]
                data = _receive_exact(conn, size, deadline)
        rcode, values = _response(data, ident, query, qtype)
    except TimeoutError:
        return observation(label, "failing", f"No DNS answer arrived before the bounded {protocol.upper()} deadline.",
                           stage="dns", reachable=False)
    except (OSError, EOFError):
        return observation(label, "failing", f"No DNS transport response was confirmed over {protocol.upper()}.",
                           stage="dns", reachable=False)
    except (ValueError, struct.error):
        return observation(label, "unknown", "A DNS response was received but could not be verified.", stage="dns")
    if rcode:
        reason = {2: "SERVFAIL", 3: "NXDOMAIN", 5: "REFUSED"}.get(rcode, f"RCODE {rcode}")
        return observation(label, "failing", f"Resolver answered {reason} for the configured canary.",
                           stage="dns", reachable=True)
    if not values:
        return observation(label, "unknown", "Resolver answered NOERROR but no direct matching canary record was verified.",
                           stage="dns", reachable=True)
    if expected is not None and expected not in values:
        return observation(label, "failing", "Resolver answered, but the configured canary address did not match.",
                           stage="dns", reachable=True)
    return observation(label, "works", "Resolver returned a matching direct canary record over " + protocol.upper() + ".",
                       stage="dns", reachable=True)


def dns_chain(config):
    query, qtype, client, upstream, expected = config
    # Both measurements originate in Thelyn; a direct upstream success does
    # not prove the configured client resolver can reach that upstream.
    return [_probe(client, query, qtype, expected, "client_resolver"),
            _probe(upstream, query, qtype, expected, "upstream_resolver"),
            observation("forwarding_path", "not_available",
                        "Both probes originate in Thelyn; the client resolver-to-upstream forwarding path was not independently observed.",
                        checked=False)]
