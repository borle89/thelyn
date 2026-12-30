#!/usr/bin/env python3
"""Upgrade a standard CE deployment to matching, previously verified local images."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile

from install_ce import compose, env_line, run

WEB_ENV = {
    "HOMELAB_COMMANDER_WEB_PUSH_STATE": "/var/lib/commander/web-push",
    "HOMELAB_COMMANDER_WEB_PUSH_SUBJECT": "${COMMANDER_WEB_PUSH_SUBJECT:-}",
    "HOMELAB_COMMANDER_WEB_ACCESS_MODE": "${COMMANDER_WEB_ACCESS_MODE:-https}",
}


def update_env(text, core_image, http_image, web_mode=None):
    """Preserve all other lines, selecting the existing HTTPS behavior by default."""
    for name, value in (("COMMANDER_MCP_IMAGE", core_image), ("COMMANDER_HTTP_IMAGE", http_image)):
        if not value:
            raise ValueError(f"{name} must not be empty")
        text, count = re.subn(r"(?m)^" + name + r"=.*$", lambda _: env_line(name, value).rstrip("\n"), text)
        if count != 1:
            raise ValueError(f"Expected one {name} in the standard installation .env")
    pattern = r"(?m)^COMMANDER_WEB_ACCESS_MODE=.*$"
    found = re.findall(pattern, text)
    if len(found) > 1:
        raise ValueError("Duplicate COMMANDER_WEB_ACCESS_MODE in deployment .env")
    if web_mode not in (None, "http", "https"):
        raise ValueError("Web access mode must be http or https")
    if not found:
        text = text.rstrip("\n") + "\n" + env_line("COMMANDER_WEB_ACCESS_MODE", web_mode or "https")
    elif web_mode:
        text = re.sub(pattern, lambda _: env_line("COMMANDER_WEB_ACCESS_MODE", web_mode).rstrip("\n"), text)
    return text


def update_web_compose(text):
    """Add only the 1.1 mappings to an installed standard Compose file."""
    anchor = "      HOMELAB_COMMANDER_POLICY_STATE_DIR:"
    lines = text.splitlines(keepends=True)
    matches = [i for i, line in enumerate(lines) if line.startswith(anchor)]
    if len(matches) != 1:
        raise ValueError("Unrecognized Web Compose environment; follow the manual upgrade guide")
    additions = [f"      {key}: {value}\n" for key, value in WEB_ENV.items()
                 if not any(line.startswith(f"      {key}:") for line in lines)]
    lines[matches[0]:matches[0]] = additions
    return "".join(lines)


def prepare_upgrade(root, core_image, http_image, web_mode=None):
    """Stage only existing deployment metadata, with a retained private backup."""
    env = root / ".env"
    web = root / "stack/web-ui/compose.yaml"
    if not env.is_file() or not web.is_file():
        raise ValueError("Expected the existing standard CE installation directory")
    new_env = update_env(env.read_text(), core_image, http_image, web_mode)
    new_web = update_web_compose(web.read_text())
    backup = Path(tempfile.mkdtemp(prefix=".thelyn-1.1-upgrade-", dir=root))
    shutil.copy2(env, backup / ".env")
    shutil.copy2(web, backup / "web-compose.yaml")
    try:
        env.write_text(new_env)
        web.write_text(new_web)
    except OSError:
        restore_manifests(root, backup)
        raise
    return backup


def restore_manifests(root, backup):
    shutil.copy2(backup / ".env", root / ".env")
    shutil.copy2(backup / "web-compose.yaml", root / "stack/web-ui/compose.yaml")


def verify_config(root, core_image, http_image, web_mode=None):
    cfg = json.loads(compose(root, "config", "--format", "json", capture=True).stdout)
    services = cfg["services"]
    web = services["web-ui"]
    if web["image"] != core_image or services["mcp"]["image"] != http_image:
        raise ValueError("Compose overrides the selected Thelyn images; inspect the deployment configuration")
    env = web.get("environment", {})
    if not env.get("HOMELAB_COMMANDER_WEB_PUSH_STATE") or "HOMELAB_COMMANDER_WEB_PUSH_SUBJECT" not in env:
        raise ValueError("Web Push configuration is missing after Compose resolution")
    actual_mode = env.get("HOMELAB_COMMANDER_WEB_ACCESS_MODE")
    if actual_mode not in ("http", "https") or (web_mode and actual_mode != web_mode):
        raise ValueError("Resolved Compose Web access mode does not match the upgrade selection")
    return actual_mode


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installation", type=Path)
    parser.add_argument("--core-image", required=True, help="Verified and already pulled Core image")
    parser.add_argument("--http-image", required=True, help="Verified and already pulled HTTP image")
    parser.add_argument("--web-mode", choices=("http", "https"), help="Keep existing mode when omitted; old installations default to HTTPS")
    args = parser.parse_args(argv)
    root = args.installation.resolve()
    try:
        # Docker context/account remain the same as the standard installer.
        run(["docker", "image", "inspect", args.core_image, args.http_image], capture=True)
        compose(root, "config", "--quiet", capture=True)
        backup = prepare_upgrade(root, args.core_image, args.http_image, args.web_mode)
        print(f"Previous deployment manifests saved at {backup}", flush=True)
        try:
            actual_mode = verify_config(root, args.core_image, args.http_image, args.web_mode)
        except Exception:
            restore_manifests(root, backup)
            raise
        # The old image/state must remain available for the documented rollback.
        # Never remove volumes, credentials, operator accounts or policy.
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0,str(Path(__file__).resolve().parent))
        from self_update_ce import public_images, provision as provision_update
        if public_images(args.core_image,args.http_image):
            if not (root/"update-worker").exists():
                provision_update(root,automatic=True)
                # Retain exact ownership for existing standard installation.
                manifest=root/"uninstall-ownership.json"
                if manifest.is_file():
                    value=json.loads(manifest.read_text())
                    if not any(item.get("path")==str(root/"update-worker") for item in value["files"]):
                        value["files"].append({"root":str(root),"path":str(root/"update-worker"),"kind":"configuration"})
                        manifest.write_text(json.dumps(value,indent=2)+"\n")
                    state=root.with_name(root.name+"-uninstall")
                    if state.is_dir():
                        run([sys.executable,Path(__file__).resolve().parents[1]/"src/homelab_commander/full_uninstall.py",
                             "refresh","--state",state,"--manifest",manifest])
                        worker=state/"worker.py"
                        if worker.is_file():
                            shutil.copyfile(Path(__file__).resolve().parents[1]/"src/homelab_commander/full_uninstall.py",worker)
        compose(root, "up", "-d", "--no-build", "--pull", "never")
        print(f"Updated deployment using {actual_mode} Web access; verify Web and MCP readiness and existing operator sign-in.")
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        print(f"Upgrade failed: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"Upgrade failed ({type(error).__name__}); inspect the deployment and retained manifest backup.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

