# First installation with Docker Compose

This walkthrough installs **Thelyn Community** on a fresh Linux Docker host.
It starts the Core with its HTTP MCP endpoint, the Web UI, shared API target
profiles, the persistent History collector and the outgoing webhook worker in
one Compose project. The browser and MCP see the same Core, Policy, targets and
audit data. Choose the published GHCR images (recommended on Linux amd64) or build from source.

## Compose environment template

For a fresh deployment the installer writes the environment values and
copies the shipped Compose overlays into the dedicated deployment directory.
It uses the same deployment variables described in
[`.env.example`](../.env.example). No password, token, managed target,
Policy or channel setting belongs in that file. Existing manual/advanced
Compose workflows and overlays remain available.

## 1. Check prerequisites

On the installation OS (not inside a container), ensure that Python 3.11 or
later, Docker Engine and the Docker Compose plugin are installed. For the
standard independent uninstall worker, use a root-owned Docker installation
on a systemd Linux host. The installer uses the local Docker daemon and
selects a single private IPv4 address on an interface with a default route and
binds both HTTP listeners to that address. The `ip` command is required for
automatic detection.

```sh
python3 --version
docker info
docker compose version
```

Git and internet access are required to obtain the release source. Install curl and OpenSSL for the verification commands below. You do not need an AI provider account, Tailscale, a public domain, a registry login, or a separately installed vault.

<a id="2-build-and-install-the-standard-ce-stack"></a>

## 2. Install the standard CE stack

Already have Thelyn installed? Follow the [manual upgrade guide](UPGRADE.md), not the fresh installer. For newer releases with the Web Update button, download the verified image digests, confirm both image configuration IDs and tag them locally with their matching release tags as shown in the [upgrade guide](UPGRADE.md#2-verify-and-download-the-selected-release).

### Verify the published release

For [v1.1.0](https://github.com/borle89/thelyn/releases/tag/v1.1.0), download and verify the release evidence in a new directory. Compare the public key fingerprint with the published project release identity in the [release verification instructions](https://github.com/borle89/thelyn/releases/download/v1.1.0/VERIFY.md). Stop if any command fails.

```sh
(
set -e
mkdir thelyn-release-1.1.0
cd thelyn-release-1.1.0
for asset in release-ed25519.pub.pem SHA256SUMS SHA256SUMS.sig \
  release-evidence.json core.spdx.json http.spdx.json VERIFY.md; do
  curl -fsSLo "$asset" \
    "https://github.com/borle89/thelyn/releases/download/v1.1.0/$asset"
done
test "$(openssl pkey -pubin -in release-ed25519.pub.pem -outform DER | sha256sum | cut -d' ' -f1)" = a7760e084001d7a5160c9dec46ce10fc8239ef367c4f5af8871a226f5aa59288
openssl pkeyutl -verify -pubin -inkey release-ed25519.pub.pem \
  -rawin -in SHA256SUMS -sigfile SHA256SUMS.sig
sha256sum -c SHA256SUMS
)
```

The signed manifest binds the release to its source commit, the two image digests, and SBOMs. For later versions, use the matching release and its own verification instructions and references.

### Install from GHCR (recommended)

On Linux amd64, use both matching verified images. They are public and downloaded without registry credentials. This example connects the installation host as the first Docker target.

```sh
(
set -e
git clone --branch v1.1.0 --depth 1 https://github.com/borle89/thelyn.git
cd thelyn
test "$(git rev-parse HEAD)" = "$(python3 -c 'import json; print(json.load(open("../thelyn-release-1.1.0/release-evidence.json"))["source"]["commit"])')"

CORE="ghcr.io/borle89/thelyn@$(python3 -c 'import json; print(next(i["digest"] for i in json.load(open("../thelyn-release-1.1.0/release-evidence.json"))["images"] if i["component"]=="core"))')"
HTTP="ghcr.io/borle89/thelyn@$(python3 -c 'import json; print(next(i["digest"] for i in json.load(open("../thelyn-release-1.1.0/release-evidence.json"))["images"] if i["component"]=="http"))')"
sudo docker pull "$CORE"
sudo docker pull "$HTTP"
sudo python3 scripts/install_ce.py /opt/thelyn \
  --core-image "$CORE" --http-image "$HTTP" --local-docker
)
```

### Build from source

If you prefer to build locally, obtain a trusted fixed source tag or commit, enter the checkout and run:

```sh
sudo python3 scripts/install_ce.py /opt/thelyn --local-docker
```

Source builds require internet access for base images and dependencies. Both installation routes perform the same deployment steps:

- Uses the two previously pulled immutable image references, or builds Core and HTTP locally when no image arguments are supplied. The generated Compose environment records the selected references.
- Creates the dedicated installation directory, empty protected credential
  map, protected infrastructure credential, Web operator state and API profile
  directories; records the installation OS for InfraScan.
- Renders the standard Compose project from the shipped manifests. The Core
  and Web share the existing internal read socket and policy state; one
  History worker uses their persistent audit source. History has its own
  owned volume so it can be retained during complete uninstall.
- Registers the existing independent uninstall worker and ownership manifest
  as the deployment owner before starting the services. The Web UI receives
  only the worker's request mailbox, not the Docker socket.
- Initializes the persistent volume, starts the stack and checks Web health,
  authenticates to MCP, lists its tools, runs a real Core read and checks
  the Web-to-Core socket. It then generates the one-time browser setup
  password **only in your local terminal**.

Keep that password private and use it immediately. This is a fresh-install
command, not a way to overwrite an existing deployment. If the chosen
directory, owner state or Docker project already exists, use a different
new directory/project or the existing installation's own management flow.
A failed setup retains its files for diagnosis rather than deleting them.

The `--local-docker` option mounts the installation host's existing Docker
socket **only into Core**. That gives Thelyn the daemon's permissions;
even a read-only mount does not make Docker API calls read-only. Choose the
intended test host before using it. Omit the option for a deployment that
will use separately configured API, SSH or remote targets instead.
For a non-default Docker socket, also supply `--docker-socket /path/to/socket`.

The default Compose project is `thelyn`, Web port 18544 and MCP port 18543.
Use `--project`, `--web-port`, and `--mcp-port` to choose unused alternatives.
Use `--address 192.168.1.10` to select the host LAN IPv4 address explicitly,
or `--address 127.0.0.1` for the local-only workflow. If detection is
ambiguous or finds no suitable address, the installer asks for `--address`;
it does not choose a public or wildcard address. The selected address must
exist on the Docker host. Both endpoints use that same address.
The independent uninstall state is a sibling directory, e.g.
`/opt/thelyn-uninstall`. On a root-owned non-systemd host,
`--manual-uninstall-worker` registers the existing local owner flow without
installing a systemd path service. See [complete installation removal](CE-UNINSTALL.md)
for manual deployment owners, rootless Docker, and ownership updates when
adding additional services or volumes.

For routine management, run ordinary Compose commands from the installation
directory. Its `.env` selects the exact installed overlay stack:

```sh
cd /opt/thelyn
sudo docker compose ps
sudo docker compose config --quiet
```

## 3. Generate a one-time password and sign in

The fresh installer selects `http` by default and prints a setup URL such as
`http://192.168.1.10:18544/setup`. Normal browser sign-in works in this mode.
**HTTP sends passwords and session data in cleartext**; use a trusted network
or an SSH tunnel. The MCP URL printed on port 18543 is also plain HTTP.

To use a trusted HTTPS reverse proxy for browser access, select it at install:

```sh
sudo python3 scripts/install_ce.py /opt/thelyn --address 127.0.0.1 --web-mode https
```

The Web backend remains HTTP on the selected address and port; configure your
proxy to terminate TLS and forward all paths to that backend. Open `/setup` at
the proxy's HTTPS address. The installer does not install or configure a proxy.
For an existing test deployment, see [Web UI access modes](WEB-UI.md#web-ui-access-modes)
for the mode change and a private Caddy example. Browser notifications require
HTTPS on remote devices. The notification settings page also links directly to
`/operator/web-push/https` for setup guidance.

For an SSH tunnel in HTTP mode, substitute your selected address and port:

```sh
ssh -N -L 18544:192.168.1.10:18544 USER@SERVER_IP
```

Keep the tunnel open and visit [http://127.0.0.1:18544/setup](http://127.0.0.1:18544/setup).
With `--address 127.0.0.1`, use `127.0.0.1` as the tunnel destination.
The [HTTPS MCP deployment](HTTPS.md) covers MCP separately; see also
[AI client setup](CE-AI-CLIENTS.md).

Enter the initial password, choose your username (default **Admin**) and
enter your new password twice. The initial password is consumed and the
browser opens the operator session. Later sign-in uses your chosen account.

If the setup password expired before the first sign-in, generate a
replacement from the same installation, in a private terminal:

```sh
cd /opt/thelyn
sudo docker compose run --rm --no-deps -T --entrypoint python web-ui \
  -c 'import os; from homelab_commander.web_bootstrap import WebBootstrap; print(WebBootstrap(os.environ["HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR"]).initialize() or "Setup already completed.")'
```

This never resets a ready account. Do not commit the password or copy it
into the Compose environment. If the page does not load, run
`sudo docker compose ps` and `sudo docker compose logs --tail=50 web-ui mcp`
from the installation directory. The Web health endpoint alone does not
prove that MCP or a managed target can be used.

## Check Docker as your first target

For an installation made with `--local-docker`, the Docker Engine on this
host is already a configured target named `local`. No additional Host Agent
or separate stdio process is required.

1. In the authenticated Web UI, open **AI Clients**, create a named token
   client for your MCP application and copy the token once into that
   application. Use the existing HTTP MCP connection
   printed by the installer, for example `http://192.168.1.10:18543/mcp`.
   Use an independently configured HTTPS reverse proxy to protect tokens in transit.
2. Connect the client and call `operation_discover` with
   `{"module":"diagnosis"}`. Confirm that `diagnosis.docker_engine` is
   advertised for the target `local`.
3. Call `operation_query` with
   `{"operation":"diagnosis.docker_engine","parameters":{"target":"local"}}`.
   Confirm that the report describes a successful Docker Engine connection.
   An empty container list is normal on a fresh test machine.
4. Open **History** in the same Web UI. After the regular History collection
   interval, filter by the named client and confirm the operation is
   recorded. Open Triage's results to read the saved diagnosis where
   applicable. If you did not connect local Docker, discover and query a
   separately configured target after adding it.

The [operator guide](CE-USER-GUIDE.md) explains the remaining target types,
such as SSH, APIs and optional Host Agent enrolment. The [Host Agent v0.2.1 release](https://github.com/borle89/thelyn/releases/tag/host-agent-v0.2.1) is independently versioned; follow the operator guide for gateway setup and enrolment.

## InfraScan installation and enrolled profiles

The authenticated InfraScan inventory includes the actual installation OS
captured during setup. It reports the installation OS, not the underlying
hypervisor or physical machine, and never substitutes the application
container's hostname. The observed timestamp indicates when the host was
captured; after 24 hours it is marked last known/stale. Rerun the capture
command from the trusted source root on the installation OS to refresh:

```sh
sudo python3 src/homelab_commander/installation_inventory.py /opt/thelyn/config/installation-host.json
sudo chown 10001:10001 /opt/thelyn/config/installation-host.json
sudo chmod 600 /opt/thelyn/config/installation-host.json
```

The same capture records private interface addresses when available.
If evidence is unavailable, enter the local MCP address manually; the
installer never infers a public address. When native Host Agents are
enrolled, InfraScan reuses their authenticated stored profile evidence.
These passive observations are not scheduled diagnoses, host updates or
generic command execution.

## Back up before updating

Record the current source revision or image digests, the installation's
`.env`, the shipped Compose stack and independent ownership manifest.
Back up its operator state, API profiles, protected configuration, Core state
and separate History volume. Protect credential-bearing backups like the
originals. See [package recovery](PACKAGE-RECOVERY.md) for recovery boundaries.

`sudo docker compose down` stops the installation without deleting the
persistent operator, Core and History data. Do not use `down -v` if you want
to keep them. The separate complete uninstall action uses the existing
owner worker and reports its selected data and retention options.

<a id="using-a-verified-public-ce-image-when-one-is-available"></a>

## Published images and later versions

Use the [container release guide](CONTAINER-RELEASE.md) and [release evidence](RELEASE-EVIDENCE.md) to select the matching verified image pair for your version and platform. Keep existing deployment data when updating rather than reinstalling over it.
