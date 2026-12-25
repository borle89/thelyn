from pathlib import Path
import os
import json
import re
import select
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request

import encrypted_recovery as encrypted


class WebRecoveryTest(unittest.TestCase):
    def test_isolated_https_entrypoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipts = root / "receipts"
            receipts.mkdir()
            source, generations, output = (root / name for name in ("source", "generations", "output"))
            for folder in (source, generations, output):
                folder.mkdir()
            (source / "config").write_bytes(b"fixture state and credentials")
            (source / "config").chmod(0o640)
            keys = root / "keys"
            encrypted.init_keypair(keys, "fixture only")
            archive = root / "archive"
            checksum = encrypted.seal(source, keys / "recipient.pem", archive)
            generation = encrypted.publish(archive, checksum, generations)
            cert, key = root / "tls.crt", root / "tls.key"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048",
                            "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "1",
                            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            script = Path(__file__).with_name("recovery_web.py")
            with subprocess.Popen([sys.executable, "-u", str(script), "--bind", "127.0.0.1",
                                   "--port", "0", "--generations", str(generations),
                                   "--keys", str(keys), "--output", str(output),
                                   "--tls-cert", str(cert), "--tls-key", str(key)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  env={**os.environ,"HOMELAB_COMMANDER_TURNBACK_WEBHOOK_RECEIPTS":str(receipts)}) as server:
                try:
                    self.assertTrue(select.select([server.stdout], [], [], 10)[0], "UI did not start")
                    line = server.stdout.readline()
                    port = int(line.rsplit(" ", 1)[-1])
                    base = f"https://localhost:{port}"
                    context = ssl.create_default_context(cafile=str(cert))

                    def request(path="/", data=None):
                        try:
                            with urllib.request.urlopen(base + path, data=data, context=context, timeout=10) as response:
                                return response.status, response.read().decode()
                        except urllib.error.HTTPError as error:
                            return error.code, error.read().decode()

                    self.assertEqual(request("/health"), (200, "ok\n"))
                    status, form = request()
                    self.assertEqual(status, 200)
                    self.assertIn(generation.name, form)
                    token = re.search(r'name="token" value="([^"]+)"', form).group(1)

                    def submit(action, password="fixture only", name=generation.name, form_token=token):
                        return request("/recover", urllib.parse.urlencode(
                            {"token": form_token, "generation": name, "passphrase": password, "action": action}).encode())

                    self.assertEqual(request("/recover")[0], 404)
                    self.assertEqual(submit("restore", form_token="wrong")[0], 400)
                    self.assertEqual(submit("restore", name="../archive")[0], 400)
                    self.assertEqual(submit("restore", password="wrong")[0], 422)
                    self.assertEqual(list(output.iterdir()), [])
                    status, result = submit("verify")
                    self.assertEqual(status, 200)
                    self.assertIn("Backup verification succeeded", result)
                    self.assertEqual(list(output.iterdir()), [])
                    status, result = submit("restore")
                    self.assertEqual(status, 200)
                    self.assertIn("Staged restore succeeded", result)
                    [restored] = list(output.iterdir())
                    self.assertEqual((restored / "config").read_bytes(), (source / "config").read_bytes())
                    self.assertEqual((restored / "config").stat().st_mode & 0o777, 0o640)
                    corrupted = bytearray(generation.read_bytes())
                    corrupted[-20] ^= 0x40
                    generation.write_bytes(corrupted)
                    self.assertEqual(submit("verify")[0], 422)
                    self.assertEqual(submit("restore")[0], 422)
                    self.assertEqual(list(output.iterdir()), [restored])
                    self.assertNotIn("fixture only", result)
                    self.assertNotIn("fixture state and credentials", result)
                    events = [json.loads(p.read_text()) for p in receipts.glob("*.json")]
                    self.assertEqual(sorted(e["kind"] for e in events),
                                     ["turnback.recovery_failed","turnback.recovery_failed","turnback.recovery_succeeded"])
                    self.assertTrue(all(e["data"]["target"]=="staged_restore" for e in events))
                    self.assertNotIn("fixture only",json.dumps(events))
                    self.assertNotIn("fixture state and credentials",json.dumps(events))
                finally:
                    server.terminate()
                    stdout, stderr = server.communicate(timeout=10)
                    self.assertNotIn("fixture only", stdout + stderr)
