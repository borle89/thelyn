# Image-only installation

Copy the appropriate Compose manifest onto each target. No Git checkout or
Dockerfile is needed by consumers. Set references to already published images;
public image references must be available before using these manifests.

```sh
export COMMANDER_CONFIG_DIR=/absolute/path/to/existing-commander-config
export COMMANDER_MCP_IMAGE='registry.example/commander/mcp@sha256:<published-manifest-digest>'
docker compose -f compose.mcp.yaml config --format json
docker compose -f compose.mcp.yaml pull mcp
docker compose -f compose.mcp.yaml run --rm --no-deps --pull never -T mcp
```

The last line is the stdio command an MCP client starts; it is not a
long-running TCP service. The operator's existing configuration is mounted
read-only and MCP audit state stays in `homelab-commander_commander-state`.
The configuration files must be readable by the UID of the selected image.

For the standard combined CE MCP/HTTPS/Web UI deployment with regular
persistent History, use the [fresh full CE quickstart](web-ui/README.md#fresh-combined-ce-quickstart).
It includes `compose.history.yaml` in the same project and does not
replace an existing audit sink or create a second profile/registry.
Standalone stdio use above remains unchanged.

For maintainers, test the full combined History stack in a disposable
local Docker project with existing local fixture images (no pulls):

```sh
TEST_COMMANDER_MCP_IMAGE=local/core:fixture \
  TEST_COMMANDER_HTTP_IMAGE=local/http:fixture \
  python3 packaging/test_history_compose.py
```

Set `TEST_HISTORY_SOURCE=1` to bind the exact current source read-only
into compatible local fixture runtimes; omit it to exercise the built
images. The test creates a fresh browser operator, a named MCP client
and actual read-only HTTP MCP operation; verifies persistent History and
restart deduplication, then removes only its disposable project/state.

On a separate, systemd-based target, select the agent image and use
`compose.agent.yaml`:

```sh
export COMMANDER_AGENT_IMAGE='registry.example/commander/agent@sha256:<published-manifest-digest>'
docker compose -f compose.agent.yaml config --format json
docker compose -f compose.agent.yaml pull agent
# Read-only probe on a systemd target; use a unit that exists there.
printf '%s\n' '{"operation":"service","unit":"systemd-journald.service","action":"status"}' |
  docker compose -f compose.agent.yaml run --rm --no-deps --pull never -T agent
```

The agent is a one-shot JSON stdin tool for status, start, stop and restart of
a named systemd service. This manifest connects to the target host's own
systemd manager; make
sure those bind paths exist and that the image has the host rights needed for
the chosen operation. This does not claim a working remote agent transport.

Update acceptance in a disposable Compose project: use two real digest
references for the selected component, record the named volume identity (`Name` and `CreatedAt` from `docker volume inspect`) and checksum
a seeded test file, change only that component's reference and run `pull
<component>` followed by its one-shot launch. Verify the started container's
Engine image ID via `docker inspect --format '{{.Image}}' <container>`, then
repeat with the original digest. Confirm the MCP volume's identity and test-file
checksum are unchanged, and the other components' image references remain
equal. For observability in that test omit `--rm` and give the test container
a unique name before inspection; remove that test container afterwards.

## Zwei Proxmox-Systeme anbinden

1. Die Betreiber-Konfiguration mit beiden HTTPS-Adressen als geschützte JSON-Datei im Thelyn einbinden und `HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG` auf ihren Containerpfad setzen:

   ```json
   {
     "node-a": {"url": "https://node-a.example.test:8006", "credential_ref": "proxmox-node-a", "ca_file": "/pve-ca/node-a.pem"},
     "proxmox-laptop": {"url": "https://laptop.example.test:8006", "credential_ref": "proxmox-laptop", "ca_file": "/pve-ca/laptop.pem"}
   }
   ```

2. Die beiden Referenzen in die **vorhandene** geschützte Konfiguration `HOMELAB_COMMANDER_CREDENTIALS_CONFIG` aufnehmen, ohne Gitea- oder andere bestehende Einträge zu ersetzen. Der jeweilige Token liegt als Datei vor, in der von Proxmox erwarteten Form `user@realm!tokenname=secret`; keine Geheimnisse in Compose, Git oder Tool-Argumente schreiben. Der HTTPS-Name muss zum Zertifikat passen, und die optionale `ca_file` zeigt pro Ziel auf die schreibgeschützt eingehängte PEM-Datei der CA. Ohne `ca_file` bleibt der normale Truststore aktiv.
3. Nur Thelyn mit den geänderten Mounts neu erstellen. Anschließend direkt über Thelyn je Ziel `proxmox_list_nodes` mit `{"target":"node-a"}` bzw. `{"target":"proxmox-laptop"}` aufrufen. Ein HTTP 401 von einem unautorisierten Netzwerktest ist kein Login-Nachweis. Erst nach korrekter Knotenzuordnung einen bereits benannten Testgast mit `proxmox_guest_status` lesend prüfen.
4. Eine dafür freigegebene Test-VM separat prüfen: Start- oder Shutdown-Auftrag mit `proxmox_guest_power`, Ergebnis mit `proxmox_task_status` lesen und den ursprünglichen Zustand verifizieren. Für produktive Gäste gelten die bestehenden Rechte und Freigaben.

## Docker management from MCP

For local Docker administration add `-f compose.local-docker.yaml` after
`-f compose.mcp.yaml`. Set `COMMANDER_LOCAL_DOCKER_GID` to the group ID of the
socket and, if needed, `COMMANDER_LOCAL_DOCKER_SOCKET` to its path. To enable
Compose service operations, also set `COMMANDER_DOCKER_COMPOSE_PROJECT` to
the project to administer. Use a disposable Docker daemon for acceptance: a
Docker socket grants the permissions of that daemon, not just one project.
No separate host agent is needed on the MCP host.

When using the wheel's `commander-package` command, pass the same ordered
Compose manifests on install, update, rollback and run. For example, after
selecting the MCP image with `install mcp <image>`, the stdio launch is:

```sh
commander-package --state /existing/private/commander-versions.json \
  --compose /path/compose.mcp.yaml --compose /path/compose.local-docker.yaml run mcp
```

This runs the recorded local image without pulling a replacement. The Docker
socket must already exist; the overlay does not create one.

## Optional Gitea reads

Set `COMMANDER_GITEA_URL` to the Gitea HTTPS base URL and
`COMMANDER_GITEA_CREDENTIAL_REF` to an entry in the existing
`/config/credentials.json` mapping. The referenced file stays in the read-only
config mount, not in Compose variables. See [Gitea setup](../docs/GITEA.md).
Without both options, no Gitea tools are added.

## Local images for maintainers

After each build recipe is present on its own Git commit, use
`sh packaging/build_local_images.sh CHECKOUT MCP_COMMIT AGENT_COMMIT NEW_OUTPUT_DIR` on a
Docker Buildx host. It loads only local images and records the image pair only
after both IDs match. It records both source commits separately. It does not publish an image or install anything.

## Read-only Compose comparison

Set `HOMELAB_COMMANDER_COMPOSE_RENDERED` in the MCP environment to an absolute path for rendered Compose JSON in the container (for example `/config/rendered-compose.json`). Generate it separately with `docker compose config --format json`; it can contain interpolated secrets, so keep it private. `compose_plan_service_config` compares only image reference and replica count. Equal tags do not establish equal image contents. The tool does not apply or restart anything.

### Test a locally built PR commit without publishing a release

Use the exact commit used by the local image builder. `--local` does not pull
from a registry. It checks the image's OCI revision label and remembers its
immutable image ID. Keep the previous image locally for an offline rollback.

```sh
python3 -m homelab_commander.package_cli --state ./packages.json --compose packaging/compose.mcp.yaml \
  install mcp "homelab-commander-local/mcp:${COMMIT}" --local --expected-revision "${COMMIT}"
python3 -m homelab_commander.package_cli --state ./packages.json --compose packaging/compose.mcp.yaml \
  run mcp
# Switch an existing selection with update instead of install. Roll back offline:
python3 -m homelab_commander.package_cli --state ./packages.json --compose packaging/compose.mcp.yaml \
  rollback mcp --local
```

For a first read-only Proxmox check, use your existing Thelyn Proxmox and
credential configuration, then run against a known test guest:

```sh
python3 packaging/smoke_proxmox_read.py --node YOUR_NODE --kind lxc --vmid YOUR_TEST_GUEST_ID
```

The check reads node inventory and the guest's status and usage in one installed
MCP session. It does not change the guest. The full live write acceptance
remains separate.

## Thelyn Self-Update (optional)

The MCP service only submits an update request, so replacing its container
does not interrupt the update. Mount a persistent directory writable by the
MCP user and the package runner. Set
`HOMELAB_COMMANDER_SELF_UPDATE_QUEUE=/state/update.request` to its request
file and set `HOMELAB_COMMANDER_SELF_UPDATE_REPOSITORY` to the exact package
repository (registry plus image path, without tag or digest).

On the Docker host, use a systemd path unit with
`PathExists=/absolute/host/path/update.request`, targeting a oneshot unit
whose command is:

```sh
commander-package --state /absolute/path/packages.json --compose /absolute/path/compose.yaml process-update --queue /absolute/host/path/update.request --repository registry.example/commander
```

Run it as the existing Docker/Compose operator with the established Registry
login. Use the same Compose project and overlays as the running MCP package.
The package state must already record the deployed MCP image; the service
must be called `mcp`, use `COMMANDER_MCP_IMAGE` and define a Docker
healthcheck. Set `COMPOSE_PROJECT_NAME` explicitly when required. An
installation with a static image or another service name needs migration
before enabling this feature.

Use `api_write` with provider `self-update`, resource `submit` and the
release's registry digest, then poll `api_read` provider `self-update`,
resource `status`. Only one update can be queued or executing. Do not clear
an interrupted `update.running` record until the deployed image and the
package state have been reconciled.
