import json
from urllib.error import HTTPError

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from homelab_commander.api_tools import api_tools, bindings, configured_api_providers, discover, public_tools
from homelab_commander.fritz_provider import ENV, RestError, fritz_operations


def config(tmp_path):
    path = tmp_path / "targets.json"
    path.write_text(json.dumps({
        "first": {"url": "http://192.0.2.1:49000", "username": "u1", "credential_ref": "ref1"},
        "other": {"url": "http://192.0.2.2:49000", "username": "u2", "credential_ref": "ref2"},
    }))
    path.chmod(0o600)
    return {ENV: str(path)}


def operation(env, name, mode="read"):
    return next(row for row in fritz_operations(env)[mode] if row[0] == name)


def soap(service, action, field, content):
    return (f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
            f'<s:Body><u:{action}Response xmlns:u="urn:dslforum-org:service:{service}:1">'
            f'<{field}>{content}</{field}></u:{action}Response></s:Body></s:Envelope>').encode()



class FritzProviderTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp_path = Path(directory.name)

    def patched(self, target, key, value):
        p = patch.object(target, key, value)
        p.start()
        self.addCleanup(p.stop)

    def test_only_configured_generic_reads(self):
        from homelab_commander.server import Tool
        assert "fritz" not in configured_api_providers({}, infrastructure=False)
        providers = configured_api_providers(config(self.tmp_path), infrastructure=False)
        generic = api_tools(Tool, providers)
        registered = bindings({tool.name: tool for tool in generic})
        rows = discover(registered, {"module": "fritz"}, lambda _: True)["operations"]
        assert {row["id"] for row in rows} == {"fritz.events", "fritz.mesh", "fritz.wifi", "fritz.catalog", "fritz.call"}
        assert all(row["targets"] == ["first", "other"] for row in rows)
        assert {(r["tool"], r["read_only"]) for r in rows} == {("operation_query", True), ("operation_execute", False)}
        assert len(public_tools()) == 6


    def test_event_and_wifi_routing(self):
        from homelab_commander import fritz_provider as m

        env = config(self.tmp_path)
        seen = []
        self.patched(m, "resolve_token", lambda ref: seen.append(ref) or "private-credential")
        def read(_opener, r):
            seen.append((r.full_url, r.get_method()))
            if r.full_url.endswith("deviceinfo"):
                return soap("DeviceInfo", "GetDeviceLog", "NewDeviceLog", "first\nsecond")
            return soap("WLANConfiguration", "X_AVM-DE_GetWLANConnectionInfo", "NewChannel", "36")
        self.patched(m, "_read", read)
        _, _, invoke, _, _, validate = operation(env, "events")
        assert validate({"target": "other", "limit": 1})
        assert not validate({"target": "http://example.test"})
        assert invoke(target="other", limit=1) == {"lines": ["first"], "truncated": True}
        assert operation(env, "wifi")[2](target="first", radio=2)["connection"] == {"NewChannel": "36"}
        assert seen == [
            "ref2", ("http://192.0.2.2:49000/upnp/control/deviceinfo", "POST"),
            "ref1", ("http://192.0.2.1:49000/upnp/control/wlanconfig2", "POST"),
        ]


    def test_mesh_same_origin_and_auth_failure(self):
        from homelab_commander import fritz_provider as m

        env = config(self.tmp_path)
        self.patched(m, "resolve_token", lambda _: "private-credential")
        calls = []
        path = ["/meshlist.lua?sid=fixture"]
        def read(_opener, r):
            calls.append(r.full_url)
            if r.get_method() == "GET":
                return b'{"nodes":[{"name":"router"}]}'
            return soap("Hosts", "X_AVM-DE_GetMeshListPath", "NewX_AVM-DE_MeshListPath", path[0])
        self.patched(m, "_read", read)
        invoke = operation(env, "mesh")[2]
        assert invoke(target="first") == {"mesh": {"nodes": [{"name": "router"}]}}
        assert calls[-1] == "http://192.0.2.1:49000/meshlist.lua?sid=fixture"
        path[0] = "//example.test/meshlist.lua"
        with self.assertRaisesRegex(RestError, "invalid"):
            invoke(target="first")
        assert len(calls) == 3

        def denied(_opener, request):
            raise HTTPError(request.full_url, 401, "", {}, None)
        self.patched(m, "_read", denied)
        with self.assertRaisesRegex(RestError, "authentication"):
            invoke(target="first")


    def test_invalid_config_and_response(self):
        from homelab_commander import fritz_provider as m

        env = config(self.tmp_path)
        path = next(self.tmp_path.iterdir())
        path.chmod(0o644)
        with self.assertRaisesRegex(RestError, "configuration"):
            fritz_operations(env)
        path.chmod(0o600)
        self.patched(m, "resolve_token", lambda _: "private-credential")
        self.patched(m, "_read", lambda *_: b'<!DOCTYPE test><test/>')
        with self.assertRaisesRegex(RestError, "invalid"):
            operation(env, "events")[2](target="first")

    def test_device_advertised_arguments_and_operator_write(self):
        from homelab_commander import fritz_provider as m

        env = config(self.tmp_path)
        self.patched(m, "resolve_token", lambda _: "box-login-secret")
        seen = []
        description = b"""<root><device><serviceList><service>
            <serviceId>urn:demo:serviceId:Demo1</serviceId>
            <serviceType>urn:demo:service:Demo:1</serviceType>
            <SCPDURL>/demo.xml</SCPDURL><controlURL>/upnp/control/demo</controlURL>
        </service></serviceList></device></root>"""
        scpd = b"""<scpd><actionList><action><name>SetEnabled</name><argumentList>
            <argument><name>NewEnable</name><direction>in</direction><relatedStateVariable>Enabled</relatedStateVariable></argument>
            <argument><name>NewLink</name><direction>out</direction><relatedStateVariable>Link</relatedStateVariable></argument>
            <argument><name>NewEnable</name><direction>out</direction><relatedStateVariable>Enabled</relatedStateVariable></argument>
        </argumentList></action></actionList><serviceStateTable>
            <stateVariable><name>Enabled</name><dataType>boolean</dataType></stateVariable>
        </serviceStateTable></scpd>"""
        def read(_opener, r):
            seen.append((r.get_method(), r.full_url))
            if r.full_url.endswith("/tr64desc.xml"):
                return description
            if r.full_url.endswith("/demo.xml"):
                return scpd
            assert "<NewEnable>1</NewEnable>" in r.data.decode()
            return b"""<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">
                <s:Body><u:SetEnabledResponse xmlns:u="urn:demo:service:Demo:1">
                <NewLink>/item?sid=123456</NewLink></u:SetEnabledResponse></s:Body></s:Envelope>"""
        self.patched(m, "_read", read)
        catalog = operation(env, "catalog")[2]
        service = "urn:demo:serviceId:Demo1"
        assert catalog(target="first")["services"][0]["id"] == service
        assert catalog(target="other", service=service)["actions"][0]["inputs"] == {"NewEnable": "boolean"}
        call = operation(env, "call", "write")[2]
        assert call(target="other", service=service, action="SetEnabled", arguments={"NewEnable": True})["result"] == {
            "NewLink": "/item?sid=[redacted]"}
        assert seen[-1] == ("POST", "http://192.0.2.2:49000/upnp/control/demo")
        with self.assertRaisesRegex(RestError, "not confirmed"):
            call(target="other", service=service, action="NotAdvertised")
        with self.assertRaisesRegex(RestError, "arguments"):
            call(target="other", service=service, action="SetEnabled")
        assert sum(method == "POST" for method, _ in seen) == 1
