"""Opt-in loopback-only disposable SSH fixture; no installed SSH config is changed."""
from pathlib import Path
import json
import os
import socket
import subprocess
import tempfile
import time
from unittest.mock import patch

import backup_delivery as delivery
import encrypted_recovery as encrypted


def run():
    assert os.geteuid() == 0, "disposable SSH daemon fixture requires root"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        profile = root / "profiles" / "fixture"
        profile.parent.mkdir(mode=0o700)
        profile.mkdir(mode=0o700)
        host_key = root / "hostkey"
        for key in (profile / "identity", host_key):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        authorized = root / "authorized_keys"
        authorized.write_text((profile / "identity.pub").read_text())
        authorized.chmod(0o600)
        known = profile / "known_hosts"
        known.write_text("commander-fixture " + host_key.with_suffix(".pub").read_text())
        known.chmod(0o600)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config = profile / "target.json"
        config.write_text(json.dumps({"host": "127.0.0.1", "port": port, "user": "root"}))
        config.chmod(0o600)
        ssh_config = root / "sshd_config"
        ssh_config.write_text(f"""ListenAddress 127.0.0.1
Port {port}
HostKey {host_key}
PidFile {root / 'sshd.pid'}
AuthorizedKeysFile {authorized}
PermitRootLogin prohibit-password
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM yes
StrictModes no
AllowUsers root
""")
        receiver, sender, source = (root / name for name in ("receiver", "sender", "source"))
        for folder in (receiver, sender, source):
            folder.mkdir(mode=0o700)
        (receiver / "generations").mkdir(mode=0o700)
        encrypted.init_keypair(receiver / "keys", "fixture only")
        (source / "config").write_bytes(os.urandom(96 * 1024))
        server = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", str(ssh_config)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            for _ in range(50):
                if server.poll() is not None:
                    raise RuntimeError(server.stderr.read().decode())
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=.1):
                        break
                except OSError:
                    time.sleep(.1)
            else:
                raise RuntimeError("fixture sshd did not listen")
            with patch.dict(os.environ, {"HOMELAB_COMMANDER_SSH_STATE": str(profile.parent)}):
                script = str(Path(delivery.__file__).resolve())
                transport = delivery.SSHTransport("fixture", script)
                delivery.register(sender, source, [], receiver, "fixture", script, transport)
                result = delivery.daily(sender, transport, "2026-01-01")
            recovered = root / "recovered"
            encrypted.restore(receiver / "generations" / result["generation"], receiver / "keys",
                              "fixture only", recovered)
            assert (recovered / "config").read_bytes() == (source / "config").read_bytes()
            print("PASS: existing-style managed SSH profile, independent receiver and >64 KiB restore")
        finally:
            server.terminate()
            _, errors = server.communicate(timeout=10)
            if errors:
                print(errors.decode(), end="")


if __name__ == "__main__":
    run()
