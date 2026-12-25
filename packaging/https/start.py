"""Start the opt-in HTTP bridge with a file-backed operator credential."""

import os
from pathlib import Path
import re
import sys


def main():
    try:
        path = Path(os.environ["COMMANDER_HTTP_CREDENTIAL_FILE"])
        with path.open("rb") as stream:
            credential = stream.read(4097).decode("ascii").rstrip("\r\n")
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", credential) or len(credential) > 4096:
            raise ValueError
        authority = os.environ["COMMANDER_HTTP_AUTHORITY"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]+)?", authority):
            raise ValueError
        port = int(os.environ.get("COMMANDER_HTTP_PORT", "8080"))
        if not 1 <= port <= 65535:
            raise ValueError
        host = os.environ.get("COMMANDER_HTTP_BIND", "127.0.0.1")
    except (OSError, KeyError, ValueError, UnicodeError):
        print("Commander HTTP: check the authority, credential file and port.", file=sys.stderr)
        return 2

    from homelab_commander.http_oidc import OidcSettings
    try:
        oidc = OidcSettings.from_environment()
    except ValueError:
        print("Commander HTTP: check the OAuth provider configuration.", file=sys.stderr)
        return 2
    from homelab_commander.webhooks import CONFIG, WebhookError, embedded_receiver, load_settings
    try:
        from homelab_commander.webhook_defaults import configure as configure_webhooks
        configure_webhooks(os.environ)
        webhook = embedded_receiver(load_settings(allow_empty=True), authority,
                                    reload_settings=lambda: load_settings(allow_empty=True)) if os.environ.get(CONFIG) else None
    except (OSError, ValueError, WebhookError):
        print("Commander HTTP: check the webhook routes and inbox permissions.", file=sys.stderr)
        return 2
    from homelab_commander.policy_startup import from_environment
    try:
        runtime = from_environment(os.environ)
    except (OSError, ValueError):
        print("Commander HTTP: check the policy state directory.", file=sys.stderr)
        return 2
    if runtime is not None or oidc is not None or webhook is not None or os.environ.get("HOMELAB_COMMANDER_WEB_CORE_SOCKET"):
        from homelab_commander.http_oidc_bridge import serve
        env = {k: v for k, v in os.environ.items()
               if k not in ("COMMANDER_HTTP_CREDENTIAL_FILE", "MCP_PROXY_AUTH_TOKEN")}
        serve(oidc, credential, authority, host, port, env, webhook=webhook,
              policy_runtime=runtime, registered_clients=runtime is not None,
              legacy_compatibility=runtime is not None)
        return 0

    env = {**os.environ, "MCP_PROXY_AUTH_TOKEN": credential}
    env.pop("COMMANDER_HTTP_CREDENTIAL_FILE", None)
    os.execvpe("mcp-proxy", [
        "mcp-proxy", "--host", host, "--port", str(port),
        "--allowed-host", authority, "--pass-environment",
        "--initialization-timeout", "15", "--", "homelab-commander-mcp",
    ], env)


if __name__ == "__main__":
    raise SystemExit(main())
