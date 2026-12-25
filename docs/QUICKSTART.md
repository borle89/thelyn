# First installation with Docker Compose

This walkthrough installs **Thelyn Community** on a fresh Linux Docker host.
It starts the Core with its HTTP MCP endpoint, the Web UI, shared API target
profiles, the persistent History collector and the outgoing webhook worker in
one Compose project. The browser and MCP see the same Core, Policy, targets and
audit data. A public image is not required for the source-build route.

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
binds the two HTTP listeners to loopback by default.

```sh
python3 --version
docker info
docker compose version
```

Obtain the trusted release source at a fixed tag or commit before running
the remaining commands from its root. Source builds require internet access
for the base images and dependencies. You do not need an AI provider
account, Tailscale, a public domain, or a separately installed vault.

## 2. Build and install the standard CE stack

For a disposable Docker host that you want to manage as your first target:

```sh
sudo python3 scripts/install_ce.py /opt/thelyn --local-docker
```

This one command performs the following existing deployment steps:

- Builds the packaged Core and its matching HTTP image locally from
  this source. The generated Compose environment records the versioned local
  image references.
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

The installer already generated the initial password. On the installation
machine open [http://127.0.0.1:18544/setup](http://127.0.0.1:18544/setup).
If your browser is on a different device, use your existing SSH access
from that device to the installation machine:

```sh
ssh -N -L 18544:127.0.0.1:18544 -L 18543:127.0.0.1:18543 USER@SERVER_IP
```

Keep the tunnel open and use the same local setup URL in the browser.
Replace the ports consistently if you chose different ports. Do not send
the operator password over unencrypted HTTP across the network.
For remote HTTPS access and different address labels, use the existing
[HTTPS deployment](HTTPS.md) and [AI client setup](CE-AI-CLIENTS.md).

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
   `http://127.0.0.1:18543/mcp` locally or through the SSH tunnel above.
   An independently configured HTTPS reverse proxy can be used instead.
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
such as SSH, APIs and optional Host Agent enrolment. Host Agent release
artifacts and its gateway must be prepared for those paths; this source
quickstart does not invent a public Agent release identity.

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

## Using a verified public CE image when one is available

An official public source archive can use the same source-build command.
When the project owner publishes and verifies an exact matching Core/HTTP
image pair, pull both immutable digest references and verify their signed
release evidence before using the same installer with the two
`--core-image` and `--http-image` options. Both must already exist locally.
The installer does not choose a registry, invent a release identity, pull
unverified images or publish anything. Keep the existing deployment data
when updating rather than reinstalling over it.

A real fresh-machine public registry pull, startup and first managed-target
workflow must be verified before an official release; source-build success
alone does not establish that public distribution acceptance.
