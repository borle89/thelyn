"""PWA assets and the real HTTP authentication boundary."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import shutil
import struct
import zlib
import subprocess
import tempfile
from threading import Thread
import unittest

from homelab_commander.web_ui import make_server
from homelab_commander import web_pwa, web_brand


class PWAHttpTest(unittest.TestCase):
    def test_public_assets_and_private_approval_route(self):
        class ExistingOperator:
            def valid(self, values):
                return False

        with make_server("127.0.0.1", 0, {"operations": []}, operator=ExistingOperator()) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                def get(path, method="GET", headers=None):
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as conn:
                        conn.request(method, path, headers=headers or {})
                        result = conn.getresponse()
                        return result.status, dict(result.getheaders()), result.read()

                status, headers, body = get("/")
                self.assertEqual(status, 200)
                self.assertIn(b'href="/manifest.webmanifest"', body)
                self.assertIn(b'src="/pwa/install.js"', body)
                self.assertIn(b'id="pwa-install" type="button" hidden', body)
                self.assertIn(b'/pwa/apple-touch-icon.png', body)
                for directive in ("manifest-src 'self'", "worker-src 'self'", "img-src 'self'", "script-src 'self'"):
                    self.assertIn(directive, headers["Content-Security-Policy"])
                self.assertEqual(headers["Cache-Control"], "no-store")
                status, _, body = get("/", headers={"Cookie": "commander_web_lang=de"})
                self.assertIn("App installieren".encode(), body)
                status, headers, body = get("/manifest.webmanifest")
                self.assertEqual((status, headers["Content-Type"]), (200, "application/manifest+json"))
                manifest = json.loads(body)
                for field in ("id", "scope", "start_url"):
                    self.assertEqual(manifest[field], "/")
                self.assertEqual(manifest["display"], "standalone")
                self.assertEqual(manifest["theme_color"], web_brand.DARK_SURFACE)
                self.assertEqual(manifest["background_color"], web_brand.DARK_SURFACE)
                self.assertEqual({i["sizes"] for i in manifest["icons"] if i["purpose"] == "any"},
                                 {"192x192", "512x512"})
                self.assertEqual([i["sizes"] for i in manifest["icons"] if i["purpose"] == "maskable"], ["512x512"])
                for asset in manifest["icons"] + [{"src": "/pwa/apple-touch-icon.png", "sizes": "180x180"}]:
                    status, headers, body = get(asset["src"])
                    self.assertEqual((status, headers["Content-Type"]), (200, "image/png"))
                    self.assertEqual(body[:8], b"\x89PNG\r\n\x1a\n")
                    width, height = struct.unpack(">II", body[16:24])
                    self.assertEqual(f"{width}x{height}", asset["sizes"])
                    self.assertEqual(headers["Cache-Control"], "no-store")
                    chunks=[];cursor=8
                    while cursor < len(body):
                        n=int.from_bytes(body[cursor:cursor+4],"big")
                        if body[cursor+4:cursor+8]==b"IDAT":
                            chunks.append(body[cursor+8:cursor+8+n])
                        cursor+=n+12
                    raw=zlib.decompress(b"".join(chunks))
                    self.assertEqual(len(raw),height*(1+3*width))
                    def pixel(x,y):
                        i=y*(1+3*width)+1+3*x
                        return raw[i:i+3]
                    self.assertEqual(pixel(0,0),bytes.fromhex(web_brand.DARK_SURFACE[1:]))
                    self.assertEqual(pixel(width//2,height//2),bytes.fromhex(web_brand.DARK_INK[1:]))
                    if asset.get("purpose")=="maskable":
                        surface=bytes.fromhex(web_brand.DARK_SURFACE[1:])
                        for y in range(height):
                            for x in range(width):
                                if (x+.5-width/2)**2+(y+.5-height/2)**2 > (width*.4)**2:
                                    self.assertEqual(pixel(x,y),surface)
                status, headers, body = get("/service-worker.js")
                self.assertEqual(status, 200)
                self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(body, web_pwa.WORKER_JS)
                status, headers, body = get("/service-worker.js", "HEAD")
                self.assertEqual((status, body), (200, b""))
                self.assertEqual(int(headers["Content-Length"]), len(web_pwa.WORKER_JS))
                self.assertEqual(get("/operator/approvals")[0], 401)
                self.assertEqual(get("/operator/approvals", "POST")[0], 405)
            finally:
                server.shutdown()
                thread.join(3)

    @unittest.skipUnless(shutil.which("node"), "Node.js not installed")
    def test_actual_javascript_handlers_in_isolated_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp) / "worker.js"
            install = Path(tmp) / "install.js"
            worker.write_bytes(web_pwa.WORKER_JS)
            install.write_bytes(web_pwa.INSTALL_JS)
            fixture = Path(__file__).with_name("web_pwa_fixture.js")
            subprocess.run(["node", str(fixture), str(worker), str(install)], check=True, timeout=10)
