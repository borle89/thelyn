import hashlib
import contextlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from homelab_commander.host_client import render_agent_install


class RepairInstallerTest(unittest.TestCase):
    def test_https_redirects_for_fresh_and_repair_downloads(self):
        import http.server
        import ssl
        import shlex
        import threading
        import shutil
        if not shutil.which("curl") or not shutil.which("openssl"):
            self.skipTest("curl and openssl are required")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cert, key = root / "cert.pem", root / "key.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                            "-days", "1", "-subj", "/CN=localhost",
                            "-addext", "subjectAltName=IP:127.0.0.1",
                            "-keyout", str(key), "-out", str(cert)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            payload = b"fixture signed artifact"
            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    if self.path in ("/redirect", "/downgrade"):
                        self.send_response(302)
                        scheme = "https" if self.path == "/redirect" else "http"
                        self.send_header("Location", f"{scheme}://127.0.0.1:{self.server.server_port}/artifact")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    else:
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                def log_message(self, *_):
                    pass
            with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(cert, key)
                server.socket = ctx.wrap_socket(server.socket, server_side=True)
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    base = f"https://127.0.0.1:{server.server_port}"
                    for repair in (False, True):
                        command = render_agent_install(
                            server="https://server.example", bundle_url=base+"/redirect",
                            digest=hashlib.sha256(payload).hexdigest(),
                            updater_url=base+"/redirect-updater", updater_digest=hashlib.sha256(payload+b" updater").hexdigest(),
                            user="agent", ca_pem=None, repair=repair, code=None if repair else 'eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg')
                        curl_lines = [line.rstrip().rstrip(chr(92)).strip() for line in command.splitlines()
                                      if line.startswith("curl -q ")]
                        self.assertEqual(len(curl_lines), 2)
                        for line in curl_lines:
                            args = shlex.split(line)
                            out = root / "download"
                            success = subprocess.run(args + ["--noproxy", "*", "--cacert", str(cert), "--output", str(out), "--", base+"/redirect"],
                                                 capture_output=True)
                            self.assertEqual(success.returncode, 0, success.stderr)
                            self.assertEqual(out.read_bytes(), payload)
                            result = subprocess.run(args + ["--noproxy", "*", "--cacert", str(cert), "--output", str(out), "--", base+"/downgrade"],
                                                    capture_output=True)
                            self.assertNotEqual(result.returncode, 0)
                finally:
                    server.shutdown()
                    worker.join()

    def test_repair_cli_renders_without_pairing(self):
        from homelab_commander.host_client import gateway_main
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            args = ["--state-dir", tmp, "repair", "--server", "https://server.example",
                    "--bundle-url", "https://example/agent", "--bundle-sha256", "a" * 64,
                    "--updater-url", "https://example/updater", "--updater-sha256", "b" * 64,
                    "--user", "agent"]
            with contextlib.redirect_stdout(output):
                self.assertEqual(gateway_main(args), 0)
            self.assertIn("sudo sh", output.getvalue())
            self.assertNotIn(" enroll ", output.getvalue())

    def test_https_redirects_for_fresh_and_repair_downloads(self):
        import http.server
        import ssl
        import shlex
        import threading
        import shutil
        if not shutil.which("curl") or not shutil.which("openssl"):
            self.skipTest("curl and openssl are required")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cert, key = root / "cert.pem", root / "key.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                            "-days", "1", "-subj", "/CN=localhost",
                            "-addext", "subjectAltName=IP:127.0.0.1",
                            "-keyout", str(key), "-out", str(cert)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            payload = b"fixture signed artifact"
            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    if self.path in ("/redirect", "/downgrade"):
                        self.send_response(302)
                        scheme = "https" if self.path == "/redirect" else "http"
                        self.send_header("Location", f"{scheme}://127.0.0.1:{self.server.server_port}/artifact")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    else:
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                def log_message(self, *_):
                    pass
            with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(cert, key)
                server.socket = ctx.wrap_socket(server.socket, server_side=True)
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    base = f"https://127.0.0.1:{server.server_port}"
                    for repair in (False, True):
                        command = render_agent_install(
                            server="https://server.example", bundle_url=base+"/redirect",
                            digest=hashlib.sha256(payload).hexdigest(),
                            updater_url=base+"/redirect-updater", updater_digest=hashlib.sha256(payload+b" updater").hexdigest(),
                            user="agent", ca_pem=None, repair=repair, code=None if repair else 'eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg')
                        curl_lines = [line.rstrip().rstrip(chr(92)).strip() for line in command.splitlines()
                                      if line.startswith("curl -q ")]
                        self.assertEqual(len(curl_lines), 2)
                        for line in curl_lines:
                            args = shlex.split(line)
                            out = root / "download"
                            success = subprocess.run(args + ["--noproxy", "*", "--cacert", str(cert), "--output", str(out), "--", base+"/redirect"],
                                                 capture_output=True)
                            self.assertEqual(success.returncode, 0, success.stderr)
                            self.assertEqual(out.read_bytes(), payload)
                            result = subprocess.run(args + ["--noproxy", "*", "--cacert", str(cert), "--output", str(out), "--", base+"/downgrade"],
                                                    capture_output=True)
                            self.assertNotEqual(result.returncode, 0)
                finally:
                    server.shutdown()
                    worker.join()

    def test_repair_cli_renders_without_pairing(self):
        from homelab_commander.host_client import gateway_main
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            args = ["--state-dir", tmp, "repair", "--server", "https://server.example",
                    "--bundle-url", "https://example/agent", "--bundle-sha256", "a" * 64,
                    "--updater-url", "https://example/updater", "--updater-sha256", "b" * 64,
                    "--user", "agent"]
            with contextlib.redirect_stdout(output):
                self.assertEqual(gateway_main(args), 0)
            self.assertIn("sudo sh", output.getvalue())
            self.assertNotIn(" enroll ", output.getvalue())

    def test_existing_install_migration_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            source = root / 'artifact.c'
            source.write_text('#include <stdio.h>\nint main(int c,char **v){if(c>1) puts("1.0.2"); return 0;}\n')
            agent = root / 'agent'
            updater = root / 'updater'
            subprocess.run(['cc', str(source), '-o', str(agent)], check=True)
            source.write_text(source.read_text().replace('1.0.2', '1.0.2') + '\n/* updater */\n')
            subprocess.run(['cc', str(source), '-Wl,--build-id=none', '-o', str(updater)], check=True)
            digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
            command = render_agent_install(server='https://server.example', bundle_url='https://example/agent',
                digest=digest(agent), updater_url='https://example/updater', updater_digest=digest(updater),
                user='agent', ca_pem=None, repair=True)
            self.assertNotIn(' enroll ', command)
            subprocess.run(['sh', '-n'], input=command, text=True, check=True)
            app = root / 'app'; app.mkdir()
            state = root / 'state'; state.mkdir()
            units = root / 'units'; units.mkdir()
            (state / 'identity.json').write_text('identity')
            (app / 'server-ca.pem').write_text('ca')
            (app / 'rootine-host-agent').write_text('old agent')
            (app / 'rootine-agent-updater').write_text('old updater')
            (app / 'owned-files.json').write_text('old inventory')
            for name in ('homelab-commander-agent.service', 'homelab-commander-agent-update.service', 'homelab-commander-agent-update.path'):
                (units / name).write_text('old unit')
            scripts = {
                'id': '#!/bin/sh\nif [ "$#" -eq 1 ]; then echo 0; else echo 1000; fi\n',
                'runuser': '#!/bin/sh\nshift 3\nexec "$@"\n',
                'curl': '#!/bin/sh\nwhile [ "$1" != --output ]; do shift; done\nout=$2; shift 3\ncase "$1" in */agent) cp "$FIX_AGENT" "$out";; *) cp "$FIX_UPDATER" "$out";; esac\n',
                'systemctl': '''#!/bin/sh
case "$1" in
 show) echo agent;;
 is-enabled) exit 1;;
 is-active) case "$*" in *packages.path|*update.service|*packages.service) exit 1;; esac;;
 enable) [ "${FAIL_ENABLE:-0}" = 0 ] || exit 1;;
esac
exit 0
''',
            }
            for name, script in scripts.items():
                path = bin_dir / name; path.write_text(script); path.chmod(0o755)
            script = command.replace('sudo sh <<', 'sh <<').replace('/opt/homelab-commander-agent', str(app)).replace('/var/lib/homelab-commander-agent', str(state)).replace('/etc/systemd/system', str(units)).replace('/run/systemd/system', str(root))
            # Pretend the newly enabled path is active in the success case.
            sysctl = bin_dir / 'systemctl'
            sysctl.write_text(sysctl.read_text().replace('*packages.path|*update.service', '*update.service'))
            env = dict(os.environ, PATH=str(bin_dir) + ':' + os.environ['PATH'], FIX_AGENT=str(agent), FIX_UPDATER=str(updater))
            failed = subprocess.run(['sh'], input=script, text=True, env=dict(env, FAIL_ENABLE='1'), capture_output=True)
            self.assertNotEqual(failed.returncode, 0, failed.stderr)
            self.assertEqual((app / 'rootine-host-agent').read_text(), 'old agent')
            self.assertEqual((app / 'rootine-agent-updater').read_text(), 'old updater')
            self.assertEqual((app / 'owned-files.json').read_text(), 'old inventory')
            self.assertFalse((units / 'homelab-commander-agent-packages.path').exists())
            result = subprocess.run(['sh'], input=script, text=True, env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((app / 'rootine-host-agent').read_bytes(), agent.read_bytes())
            self.assertEqual((state / 'identity.json').read_text(), 'identity')
            self.assertEqual((app / 'server-ca.pem').read_text(), 'ca')
            self.assertEqual((units / 'homelab-commander-agent.service').read_text(), 'old unit')
            self.assertTrue((units / 'homelab-commander-agent-packages.path').exists())


if __name__ == '__main__':
    unittest.main()
