from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
import socket
from socketserver import UDPServer, BaseRequestHandler, TCPServer
import struct
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest

from homelab_commander import diagnosis_dns, triage_results
from homelab_commander.server import Server, configured_registry
from homelab_commander.web_ui import OperatorAuth, make_server, _web_routes


def reply(request, mode="ok"):
    ident = struct.unpack_from("!H", request)[0]
    rcode = 2 if mode == "servfail" else 0
    count = 0 if rcode or mode == "tc" else 1
    flags = 0x8180 | rcode | (0x0200 if mode == "tc" else 0)
    if mode == "wrong-id":
        ident = (ident + 1) % 65536
    data = struct.pack("!6H", ident, flags, 1, count, 0, 0) + request[12:]
    if count:
        addr = b"\xc0\x00\x02\x02" if mode == "wrong-address" else b"\xc0\x00\x02\x01"
        data += b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 30, 4) + addr
    return data


class UDPFixture(BaseRequestHandler):
    def handle(self):
        request, conn = self.request
        self.server.calls += 1
        mode = self.server.mode
        if mode == "drop":
            return
        if mode == "forward":
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as forward:
                forward.settimeout(.3)
                forward.sendto(request, self.server.upstream)
                try:
                    data = forward.recv(65535)
                except TimeoutError:
                    data = reply(request, "servfail")
        else:
            data = reply(request, mode)
        conn.sendto(data, self.client_address)


class TCPFixture(BaseRequestHandler):
    def handle(self):
        self.server.calls += 1
        self.request.settimeout(1)
        with self.request.makefile("rb") as stream:
            head = stream.read(2)
            if len(head) != 2:
                return
            size = struct.unpack("!H", head)[0]
            data = reply(stream.read(size))
        self.request.sendall(struct.pack("!H", len(data)) + data)


class ManualDNSUITests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.root = root
        upstream = UDPServer(("127.0.0.1", 0), UDPFixture)
        upstream.calls = 0
        upstream.mode = "ok"
        self.start(upstream)
        client = UDPServer(("127.0.0.1", 0), UDPFixture)
        client.calls = 0
        client.mode = "forward"
        client.upstream = upstream.server_address
        self.start(client)
        self.upstream = upstream
        self.client = client
        config = root / "dns.json"
        config.write_text(json.dumps({"chains":{"fixture":{
            "query":"canary.invalid.", "type":"A", "expected_address":"192.0.2.1",
            "client_resolver":{"address":"127.0.0.1","port":client.server_address[1]},
            "upstream_resolver":{"address":"127.0.0.1","port":upstream.server_address[1]}}}}))
        config.chmod(0o600)
        self.env = {diagnosis_dns.CONFIG:str(config), triage_results.STATE_ENV:str(root / "triage.sqlite")}
        self.server = self.new_mcp()
        token = root / "token"
        token.write_text("test-key")
        ui = make_server("127.0.0.1", 0, self.discover(), operator=OperatorAuth(token),
                         read=lambda args: self.query(args["operation"], **args["parameters"]))
        self.port = ui.server_port
        self.start(ui)

    def start(self, service):
        worker = Thread(target=service.serve_forever)
        worker.start()
        self.addCleanup(service.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(service.shutdown)

    def new_mcp(self):
        registry = configured_registry(self.env)
        return Server(None, "operator-fixture", registry=registry, audit=StringIO(),
                      local_tools=frozenset(registry))

    def discover(self):
        return json.loads(self.server._call({"name":"operation_discover","arguments":{}})["content"][0]["text"])

    def query(self, operation, **params):
        payload = self.server._call({"name":"operation_query","arguments":{"operation":operation,"parameters":params}})
        self.assertFalse(payload.get("isError"), payload)
        return json.loads(payload["content"][0]["text"])

    def get(self, path, auth=True):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", path, headers={"Authorization":"Bearer test-key"} if auth else {})
            response = conn.getresponse()
            return response.status, response.read().decode()
        finally:
            conn.close()

    def test_synthetic_forwarding_chain_failure_and_result_ui(self):
        # The fixture actually forwards once; the second upstream query is
        # Commander's independent check, not an asserted forwarding path.
        good = self.query("diagnosis.dns_chain", target="fixture")
        self.assertEqual(self.client.calls, 1)
        self.assertEqual(self.upstream.calls, 2)
        self.assertEqual([x["status"] for x in good["checks"]], ["works","works","not_available"])
        self.assertEqual(good["result_status"], "incomplete")
        self.assertIsNone(good["first_failure"])
        self.upstream.mode = "servfail"
        failed = self.query("diagnosis.dns_chain", target="fixture")
        self.assertEqual([x["status"] for x in failed["checks"]], ["failing","failing","not_available"])
        self.assertIn("SERVFAIL", failed["first_failure"]["evidence"])
        self.assertEqual(failed["result_status"], "failing")
        self.upstream.mode = "ok"
        self.client.mode = "servfail"
        front_failed = self.query("diagnosis.dns_chain", target="fixture")
        self.assertEqual([x["status"] for x in front_failed["checks"]], ["failing","works","not_available"])
        self.assertEqual(front_failed["result_status"], "failing")
        self.assertIn("does not establish", front_failed["next_step"])
        counts = (self.client.calls, self.upstream.calls)
        self.server = self.new_mcp()
        self.assertEqual(self.get("/operator/triage", auth=False)[0], 401)
        self.assertIn("/operator/triage", self.get("/")[1])
        status, page = self.get("/operator/triage?status=failing")
        self.assertEqual(status, 200)
        self.assertIn(failed["result_id"], page)
        self.assertNotIn(good["result_id"], page)
        status, detail = self.get("/operator/triage?result_id=" + failed["result_id"])
        self.assertEqual(status, 200)
        self.assertIn("SERVFAIL", detail)
        self.assertIn("not checked", detail)
        self.assertNotIn("192.0.2.1", detail)
        self.assertNotIn("canary.invalid", detail)
        self.assertEqual(self.get("/operator/triage?result_id=bad")[0], 400)
        self.assertEqual((self.client.calls, self.upstream.calls), counts)
        routes = _web_routes(self.discover())
        self.assertIn("diagnosis.result", routes)
        self.assertIn("diagnosis.history", routes)
        self.assertNotIn("diagnosis.dns_chain", routes)

    def test_timeout_unexpected_response_and_tcp_fallback(self):
        self.client.mode = "drop"
        started = time.monotonic()
        result = self.query("diagnosis.dns_chain", target="fixture")
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("deadline", result["first_failure"]["evidence"])
        self.assertEqual(result["checks"][1]["status"], "works")
        self.client.mode = "wrong-id"
        result = self.query("diagnosis.dns_chain", target="fixture")
        self.assertEqual(result["checks"][0]["status"], "unknown")
        self.client.mode = "wrong-address"
        result = self.query("diagnosis.dns_chain", target="fixture")
        self.assertIn("did not match", result["first_failure"]["evidence"])
        tcp = TCPServer(self.client.server_address, TCPFixture)
        tcp.calls = 0
        self.start(tcp)
        self.client.mode = "tc"
        result = self.query("diagnosis.dns_chain", target="fixture")
        self.assertEqual(tcp.calls, 1)
        self.assertIn("TCP", result["checks"][0]["evidence"])

    def test_unconfigured_chain_and_arbitrary_parameters_rejected(self):
        answer = self.server._call({"name":"operation_query","arguments":{
            "operation":"diagnosis.dns_chain","parameters":{"target":"fixture","address":"another.invalid"}}})
        self.assertTrue(answer.get("isError"))
        answer = self.server._call({"name":"operation_query","arguments":{
            "operation":"diagnosis.dns_chain","parameters":{"target":"unknown"}}})
        self.assertTrue(answer.get("isError"))
        self.assertEqual(self.upstream.calls, 0)
        self.assertEqual(self.client.calls, 0)
