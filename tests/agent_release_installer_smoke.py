#!/usr/bin/env python3
"""Real staged artifacts and gateway; systemd and UID changes are simulated."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import platform
import shlex
import ssl
import subprocess
import tempfile

from aiohttp import web
from homelab_commander.host_client import AgentRegistry, AgentGateway, make_agent_app, render_agent_install


def sha(data):
    return hashlib.sha256(data).hexdigest()


async def trial(args, secure, failure=None, *, account_exists=True):
    with tempfile.TemporaryDirectory(prefix="thelyn-install-") as work:
        tmp = Path(work)
        cert, key = tmp / "cert", tmp / "key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        registry = AgentRegistry(":memory:")
        gateway = AgentGateway(registry)
        app = make_agent_app(registry, gateway)
        arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine().lower()]
        assets = args.assets
        manifest = json.loads((assets / "manifest.json").read_text())
        version = manifest["version"]
        pair = next(e for e in manifest["install_pairs"] if e["platform"] == f"linux-{arch}")
        agent_bytes = (assets / pair["agent"]["asset"]).read_bytes()
        updater_bytes = (assets / pair["updater"]["asset"]).read_bytes()
        if failure == "updater-digest":
            updater_bytes += b"tampered"
        if failure == "updater-version":
            updater_bytes = args.mismatched_updater.read_bytes()

        async def agent_artifact(_request):
            return web.Response(body=agent_bytes)

        async def updater_artifact(_request):
            return web.Response(body=updater_bytes)

        app.router.add_get("/agent-download", agent_artifact)
        app.router.add_get("/updater-download", updater_artifact)
        runner = web.AppRunner(app)
        await runner.setup()
        secured = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls)
        await secured.start()
        asset_origin = f"https://127.0.0.1:{runner.addresses[0][1]}"
        if not secure:
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
        origin = f"{'https' if secure else 'http'}://127.0.0.1:{runner.addresses[-1][1]}"
        inventory = json.loads((assets / pair["owned_inventory"]).read_text())
        updater_digest = sha(updater_bytes) if failure == "updater-version" else pair["updater"]["sha256"]
        code = registry.issue("lab")
        script = render_agent_install(server=origin, bundle_url=asset_origin + "/agent-download",
                                      digest=pair["agent"]["sha256"],
                                      updater_url=asset_origin + "/updater-download", updater_digest=updater_digest,
                                      user="rootine-agent", ca_pem=cert.read_text(), code=code, inventory=inventory)
        for old, new in (("/opt/homelab-commander-agent", tmp / "app"),
                         ("/var/lib/homelab-commander-agent", tmp / "state"),
                         ("/etc/systemd/system", tmp / "units"), ("/run/systemd/system", tmp / "systemd")):
            assert old in script, old
            script = script.replace(old, str(new))
        (tmp / "systemd").mkdir()
        units = tmp / "units"
        units.mkdir()
        fake = tmp / "bin"
        fake.mkdir()
        if account_exists:
            (tmp / "account").touch()
        commands = {
            "sudo": 'exec "$@"',
            "id": 'if [ "$#" -eq 1 ]; then echo 0; else echo 10001; fi',
            "chown": ':',
            "runuser": 'shift 3; exec "$@"',
            "systemctl": 'printf "%s\n" "$*" >> "$CALLS"',
            "getent": '[ "$1" = passwd ] && [ "$2" = thelyn-agent ] && test -f "$ACCOUNT"',
            "useradd": 'test ! -e "$ACCOUNT" && test "$1 $2 $3" = "--system --no-create-home --user-group" && test "$6" = --shell && test "$8 $9" = "-- thelyn-agent" && touch "$ACCOUNT" && echo create >> "$ACCOUNT_LOG"',
            "userdel": 'test "$*" = "-- thelyn-agent" && rm "$ACCOUNT" && echo delete >> "$ACCOUNT_LOG"',
        }
        for name, body in commands.items():
            f = fake / name
            f.write_text("#!/bin/sh\n" + body + "\n")
            f.chmod(0o755)
        env = dict(os.environ, PATH=str(fake) + os.pathsep + os.environ["PATH"], CALLS=str(tmp / "calls"))
        env.update(ACCOUNT=str(tmp / "account"), ACCOUNT_LOG=str(tmp / "account-log"))
        agents = []
        try:
            proc = await asyncio.create_subprocess_exec("sh", stdin=asyncio.subprocess.PIPE,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                        env=env)
            out, err = await asyncio.wait_for(proc.communicate(script.encode()), 30)
            assert code.encode() not in out + err
            account_log = (tmp / "account-log").read_text().splitlines() if (tmp / "account-log").exists() else []
            if failure:
                error = {"updater-digest": b"updater binary digest mismatch",
                         "updater-version": b"not from the same release version"}[failure]
                assert proc.returncode != 0 and error in err, (out, err)
                assert not list(units.iterdir()) and not (tmp / "app").exists() and not (tmp / "state").exists()
                assert not (tmp / "calls").exists()
                assert registry.db.execute("SELECT agent_id FROM pairing").fetchall() == [("lab",)]
                expected = ["create", "delete"] if not account_exists and failure == "updater-version" else []
                assert account_log == expected and (tmp / "account").exists() == account_exists
                print(f"{failure}: rejected before pairing or installing any service")
                return

            assert proc.returncode == 0, (out, err)
            assert account_log == ([] if account_exists else ["create"])
            assert (tmp / "account").exists()
            assert sha((tmp / "app" / "rootine-host-agent").read_bytes()) == pair["agent"]["sha256"]
            assert sha((tmp / "app" / "rootine-agent-updater").read_bytes()) == pair["updater"]["sha256"]
            assert json.loads((tmp / "app" / "owned-files.json").read_text()) == inventory
            installer_receipt = json.loads((tmp / "app" / "installer-files.json").read_text())
            assert installer_receipt["install_version"] == version
            assert installer_receipt["platform"] == f"linux-{arch}"
            assert len(installer_receipt["files"]) == 6
            for item in installer_receipt["files"]:
                file = (units if item["path"].endswith((".service", ".path")) else tmp / "app") / item["path"]
                assert sha(file.read_bytes()) == item["sha256"]
            assert (tmp / "calls").read_text().splitlines() == [
                "daemon-reload",
                "enable --now homelab-commander-agent.service homelab-commander-agent-update.path",
                "is-active --quiet homelab-commander-agent.service",
                "is-active --quiet homelab-commander-agent-update.path",
                "enable --now homelab-commander-agent-packages.path",
                "is-active --quiet homelab-commander-agent-packages.path",
            ]
            agent_unit = (units / "homelab-commander-agent.service").read_text()
            updater_unit = (units / "homelab-commander-agent-update.service").read_text()
            assert "User=thelyn-agent" in agent_unit and "--system-updater" in agent_unit
            assert "Alias=thelyn-agent.service" in agent_unit
            assert "Type=oneshot" in updater_unit and "--system-worker" in updater_unit
            assert "/update-request.json" in (units / "homelab-commander-agent-update.path").read_text()
            command = shlex.split(next(l.split("=", 1)[1] for l in agent_unit.splitlines()
                                       if l.startswith("ExecStart=")))
            for _ in range(2):
                agent = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.DEVNULL,
                                                             stderr=asyncio.subprocess.DEVNULL)
                agents.append(agent)
                for _ in range(80):
                    if "lab" in gateway.sessions:
                        break
                    assert agent.returncode is None, "agent exited before handshake"
                    await asyncio.sleep(.05)
                health = await asyncio.wait_for(gateway.request("lab", {"operation": "health"}), 5)
                assert health == {"status": "ok", "protocol": 1, "version": version, "platform": "linux/" + arch}
                agent.terminate()
                await asyncio.wait_for(agent.wait(), 5)
                for _ in range(80):
                    if "lab" not in gateway.sessions:
                        break
                    await asyncio.sleep(.05)
                assert "lab" not in gateway.sessions
            print(f"{origin.split(':')[0].upper()}: paired release binaries + unchanged passive worker + native health/reconnect")
        finally:
            for agent in agents:
                if agent.returncode is None:
                    agent.kill()
                    await agent.wait()
            await runner.cleanup()
            registry.db.close()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("assets", type=Path)
    parser.add_argument("--mismatched-updater", type=Path, required=True)
    args = parser.parse_args()
    for secure in (False, True):
        await trial(args, secure, account_exists=not secure)
    for failure in ("updater-digest", "updater-version"):
        await trial(args, True, failure, account_exists=False)
        await trial(args, True, failure, account_exists=True)


if __name__ == "__main__":
    asyncio.run(main())
