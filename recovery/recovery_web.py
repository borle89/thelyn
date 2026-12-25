"""Standalone Turnback Recovery UI: independent, explicit staged file recovery."""
import argparse
import html
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import secrets
import ssl
import tarfile
import urllib.parse
import uuid

import encrypted_recovery as encrypted
import rootine_recovery as recovery
from turnback_events import record, WATCHDOG_ENV


def generation_names(folder):
    return sorted((p.name for p in folder.iterdir()
                   if encrypted.GENERATION.fullmatch(p.name)
                   and p.is_file() and not p.is_symlink()), reverse=True)


class RecoveryServer(HTTPServer):
    def __init__(self, address, generations, keys, output):
        self.generations = recovery.directory(generations)
        self.keys = recovery.directory(keys)
        self.output = recovery.directory(output)
        self.form_token = secrets.token_urlsafe(32)
        super().__init__(address, RecoveryHandler)


class RecoveryHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        # Recovery passphrases and operator choices never enter access logs.
        pass

    def send_content(self, status, content, content_type="text/html; charset=utf-8"):
        payload = content.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(payload)

    def page(self, status=200, message=""):
        names = generation_names(self.server.generations)
        options = "".join(f'<option value="{html.escape(name)}">{html.escape(name)}</option>' for name in names)
        disabled = "" if names else " disabled"
        notice = ("<p role=\"status\">" + html.escape(message) + "</p>") if message else ""
        if not names:
            notice += "<p>No completed backup generations are available.</p>"
        self.send_content(status, f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Turnback Recovery</title><style>
body{{font:1rem system-ui;max-width:44rem;margin:3rem auto;padding:0 1rem;color:#17252e}}
main{{padding:1.5rem;border:1px solid #9aadb5;border-radius:.75rem}}label{{display:block;margin:1rem 0}}
select,input,button{{font:inherit;padding:.6rem;max-width:100%;box-sizing:border-box}}button{{margin:.4rem}}
</style><main><h1>Turnback Recovery</h1>
<p>Independent recovery · no connection to Commander required.</p>
<p>Verify an encrypted backup or restore its verified files to a new staging directory. This does not start, replace or overwrite Commander.</p>
{notice}<form method="post" action="/recover">
<input type="hidden" name="token" value="{self.server.form_token}">
<label>Backup generation<br><select name="generation" required{disabled}>{options}</select></label>
<label>Recovery passphrase<br><input name="passphrase" type="password" autocomplete="off" required{disabled}></label>
<button name="action" value="verify"{disabled}>Verify backup</button>
<button name="action" value="restore"{disabled}>Restore files to staging</button>
</form></main></html>""")

    def do_GET(self):
        if self.path == "/":
            self.page()
        elif self.path == "/health":
            self.send_content(200, "ok\n", "text/plain; charset=utf-8")
        else:
            self.send_content(404, "Not found\n", "text/plain; charset=utf-8")

    def do_POST(self):
        if self.path != "/recover":
            self.send_content(404, "Not found\n", "text/plain; charset=utf-8")
            return
        try:
            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384:
                raise ValueError
            data = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"),
                                        strict_parsing=True, max_num_fields=4)
            if set(data) != {"token", "generation", "passphrase", "action"} or any(len(v) != 1 for v in data.values()):
                raise ValueError
            token, generation, passphrase, action = (data[key][0] for key in ("token", "generation", "passphrase", "action"))
            if not secrets.compare_digest(token.encode(), self.server.form_token.encode()):
                raise ValueError
            if generation not in generation_names(self.server.generations) or action not in {"verify", "restore"}:
                raise ValueError
        except (ValueError, UnicodeError):
            self.page(400, "Invalid recovery request.")
            return
        archive = self.server.generations / generation
        attempt = uuid.uuid4().hex
        incident = "manual-" + attempt
        if os.environ.get(WATCHDOG_ENV):
            try:
                state = json.loads(Path(os.environ[WATCHDOG_ENV]).read_text())
                if isinstance(state,dict) and state.get("started") and isinstance(state.get("incident_id"),str) and state["incident_id"]:
                    incident = state["incident_id"]
            except (OSError,ValueError,TypeError):
                pass
        try:
            if action == "verify":
                entries = encrypted.verify_encrypted(archive, self.server.keys, passphrase, self.server.output)
                self.page(200, f"Backup verification succeeded ({entries} entries). No files restored.")
            else:
                target = self.server.output / ("restore-" + uuid.uuid4().hex)
                entries = encrypted.restore(archive, self.server.keys, passphrase, target)
                record("turnback.recovery_succeeded",
                       {"incident_id":incident,"recovery_ref":target.name,"outcome":"succeeded","target":"staged_restore"},
                       attempt)
                self.page(200, f"Staged restore succeeded ({entries} entries): {target.name}. Commander was not started.")
        except (OSError, recovery.RecoveryError, tarfile.TarError, ValueError):
            if action == "restore":
                record("turnback.recovery_failed",
                       {"incident_id":incident,"recovery_ref":generation,"outcome":"failed","target":"staged_restore",
                        "reason":"staged_restore_failed"},attempt)
            self.page(422, "Recovery failed. Check the passphrase and backup integrity. No active installation was changed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--generations", type=Path, required=True)
    parser.add_argument("--keys", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--tls-cert", type=Path)
    parser.add_argument("--tls-key", type=Path)
    args = parser.parse_args()
    if bool(args.tls_cert) != bool(args.tls_key):
        parser.error("Provide both TLS certificate and key, or neither when using a TLS proxy.")
    with RecoveryServer((args.bind, args.port), args.generations, args.keys, args.output) as server:
        if args.tls_cert:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(args.tls_cert, args.tls_key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
        print(f"Turnback Recovery listening on port {server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
