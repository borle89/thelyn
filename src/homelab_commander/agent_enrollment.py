"""One private issuer for operator-approved agent-install surfaces."""
import json
import os
import re
import sqlite3
from pathlib import Path
import stat

from .host_client import AgentRegistry, _encode_link, _gateway_call, render_agent_install


def issuer_from_env(environ=None):
    """Return a callable taking only an agent ID, or None when not configured.

    The caller must enforce existing operator authentication and must not audit
    the returned command: it includes the short-lived enrollment code.
    """
    env = os.environ if environ is None else environ
    state = env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_STATE")
    if not state:
        return None
    directory = Path(state)
    settings = dict(
        server=env.get("HOMELAB_COMMANDER_AGENT_INSTALL_ORIGIN"),
        bundle_url=env.get("HOMELAB_COMMANDER_AGENT_BINARY_URL"),
        digest=env.get("HOMELAB_COMMANDER_AGENT_BINARY_SHA256"),
        updater_url=env.get("HOMELAB_COMMANDER_AGENT_UPDATER_BINARY_URL"),
        updater_digest=env.get("HOMELAB_COMMANDER_AGENT_UPDATER_BINARY_SHA256"),
        user=env.get("THELYN_AGENT_SERVICE_USER", env.get("HOMELAB_COMMANDER_AGENT_SERVICE_USER")),
        ca_pem=None,
    )
    ca = env.get("HOMELAB_COMMANDER_AGENT_CA_FILE")
    inventory = env.get("HOMELAB_COMMANDER_AGENT_BINARY_INVENTORY_FILE")

    def issue_agent_install(agent_id):
        if not directory.is_absolute():
            raise ValueError("agent gateway state path must be absolute")
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("invalid agent gateway state directory")
        db = directory / "agents.sqlite3"
        db_info = db.lstat()
        if not stat.S_ISREG(db_info.st_mode) or db_info.st_uid != os.geteuid():
            raise ValueError("invalid agent gateway registry")
        options = dict(settings)
        if ca:
            options["ca_pem"] = Path(ca).read_text(encoding="utf-8")
        bundles = None
        if env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET"):
            reply = _gateway_call(agent_id, {"operation": "installer_release"})
            if reply != {"configured": False}:
                if set(reply) != {"configured", "bundles"} or reply["configured"] is not True:
                    raise ValueError("connected agent installation metadata was not confirmed")
                bundles = reply["bundles"]
                if not isinstance(bundles, dict) or set(bundles) != {"linux-amd64", "linux-arm64"}:
                    raise ValueError("connected agent installation architectures were not confirmed")
                versions = set()
                for platform, item in bundles.items():
                    if not isinstance(item, dict) or set(item) != {"bundle_url", "digest", "updater_url", "updater_digest", "inventory"}:
                        raise ValueError("invalid connected installation metadata")
                    metadata = item["inventory"]
                    if not isinstance(metadata, dict) or metadata.get("platform") != platform or not isinstance(metadata.get("version"), str):
                        raise ValueError("invalid connected installation inventory")
                    versions.add(metadata["version"])
                if len(versions) != 1:
                    raise ValueError("connected installation versions do not match")
        if bundles is None and inventory:
            options["inventory"] = json.loads(Path(inventory).read_text(encoding="utf-8"))

        def render(code):
            if bundles is None:
                return render_agent_install(code=code, **options)
            amd = render_agent_install(code=code, **(options | bundles["linux-amd64"]))
            arm = render_agent_install(code=code, **(options | bundles["linux-arm64"]))
            return ('case "$(uname -m)" in\n'
                    "  x86_64|amd64)\n" + amd + "  ;;\n"
                    "  aarch64|arm64)\n" + arm + "  ;;\n"
                    "  *) printf '%s\\n' 'Unsupported agent architecture.' >&2; false ;;\n"
                    "esac\n")

        render(_encode_link(bytes(32)))
        try:
            registry = AgentRegistry(db)
            try:
                return render(registry.issue(agent_id))
            finally:
                registry.db.close()
        except sqlite3.Error:
            raise OSError("agent gateway registry unavailable") from None

    return issue_agent_install


def agent_install_api_operation(issue_agent_install):
    """Expose the same issuer as an authenticated generic Thelyn action."""
    def valid(arguments):
        agent_id = arguments.get("agent_id")
        return (set(arguments) == {"agent_id"} and isinstance(agent_id, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", agent_id) is not None)

    def invoke(agent_id):
        return {"install_command": issue_agent_install(agent_id)}

    schema = {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$"}
    return ("install_command", "Create a one-time installation command with a proposed new agent_id; this is not an existing target alias.",
            invoke, {"agent_id": schema}, {}, valid)
