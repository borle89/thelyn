# Update an existing Thelyn Community installation without an Update button

Thelyn 1.1.1-rc.1 and rc.2 can check for newer releases, but do not yet have
the Web Update button. Use the existing standard deployment's upgrade helper.
Do **not** reinstall Thelyn, remove volumes, change Policy, or replace your
configuration. The public images can be downloaded anonymously.

## 1. Identify your installation and choose the release

Run these commands on the Docker host with the same Docker context and owner
account used for your installation (not inside a container):

```sh
sudo docker ps --filter label=com.docker.compose.service=web-ui \
  --format '{{.ID}} {{.Names}}'
```

If several installations are listed, identify the one you want. Replace
`WEB_CONTAINER_ID` with that container's ID from the output:

```sh
sudo docker inspect --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' WEB_CONTAINER_ID
```

That is normally the directory that contains the existing `.env` and
`stack/` directory, for example `/opt/thelyn`. Verify that it is the intended
standard CE project. Use your actual path below.

Stable receives final releases (currently 1.1.0); Beta receives explicitly
published prereleases. The example uses **v1.1.1-rc.3 (Beta)**. For Stable,
choose the latest final release on [GitHub Releases](https://github.com/borle89/thelyn/releases).
Do not use these instructions to downgrade a newer installation merely
because you changed the channel.

## 2. Verify and download the selected release

You need Git, curl, OpenSSL, Python 3.11+, Docker and Docker Compose on the
installation host. These commands use Bash. Stop if any command fails.
No Registry or GitHub login is needed.

```bash
set -euo pipefail
ROOT=/opt/thelyn
TAG=v1.1.1-rc.3
WORK=$(mktemp -d)
cd "$WORK"
for asset in release-ed25519.pub.pem SHA256SUMS SHA256SUMS.sig; do
  curl -fsSLo "$asset" \
    "https://github.com/borle89/thelyn/releases/download/$TAG/$asset"
done

test "$(openssl pkey -pubin -in release-ed25519.pub.pem -outform DER | sha256sum | cut -d' ' -f1)" = a7760e084001d7a5160c9dec46ce10fc8239ef367c4f5af8871a226f5aa59288
openssl pkeyutl -verify -pubin -inkey release-ed25519.pub.pem \
  -rawin -in SHA256SUMS -sigfile SHA256SUMS.sig

# The signed checksum list determines which release assets exist.
# Older final releases may not have a separate release-notes file.
while read -r hash asset; do
  asset=${asset#\*}
  case "$asset" in
    release-ed25519.pub.pem|release-evidence.json|RELEASE-NOTES.md|core.spdx.json|http.spdx.json|VERIFY.md) ;;
    *) echo "Unexpected release asset: $asset" >&2; exit 1 ;;
  esac
  if [ ! -f "$asset" ]; then
    curl -fsSLo "$asset" "https://github.com/borle89/thelyn/releases/download/$TAG/$asset"
  fi
done < SHA256SUMS
sha256sum -c SHA256SUMS

git clone --branch "$TAG" --depth 1 https://github.com/borle89/thelyn.git source
test "$(git -C source rev-parse HEAD)" = "$(python3 -c 'import json; print(json.load(open("release-evidence.json"))["source"]["commit"])')"

mapfile -t IMAGES < <(python3 - "$TAG" <<'PY'
import json,re,sys
tag=sys.argv[1]
e=json.load(open("release-evidence.json"))
assert e["version"] == tag.removeprefix("v")
for component,suffix in (("core",""),("http","-https")):
    row, = [i for i in e["images"] if i["component"]==component]
    assert row["tag"] == "ghcr.io/borle89/thelyn:"+tag+suffix
    assert row["platform"] == "linux/amd64"
    for field in ("digest","config_id"):
        assert re.fullmatch(r"sha256:[0-9a-f]{64}",row[field])
    print("ghcr.io/borle89/thelyn@"+row["digest"])
    print(row["config_id"])
    print(row["tag"])
PY
)
test "${#IMAGES[@]}" -eq 6
sudo docker pull "${IMAGES[0]}"
sudo docker pull "${IMAGES[3]}"
test "$(sudo docker image inspect --format '{{.Id}}' "${IMAGES[0]}")" = "${IMAGES[1]}"
test "$(sudo docker image inspect --format '{{.Id}}' "${IMAGES[3]}")" = "${IMAGES[4]}"
sudo docker tag "${IMAGES[0]}" "${IMAGES[2]}"
sudo docker tag "${IMAGES[3]}" "${IMAGES[5]}"
CORE="${IMAGES[2]}"
HTTP="${IMAGES[5]}"
```

Both local tags now point to the exact signed, digest-pinned images. The Core
and `-https` image must belong to the same release. The standard update
worker needs those versioned references; do not replace them with a
floating tag. The script does not use a private Registry.

## 3. Back up the existing installation

The update can briefly interrupt the Web and MCP services. Use your normal
verified state backup, including the installation directory, owner metadata
and both persistent volumes. See the [recovery guide](PACKAGE-RECOVERY.md).
These example commands capture the standard project's manifests and scoped
persistent state while its services are stopped. Keep the backup private.
The old local images must remain available for rollback.

```bash
cd "$ROOT"
sudo test -f .env
sudo test -d stack
PROJECT=$(sudo docker compose --env-file .env config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')
OLD_CORE_ID=$(sudo docker inspect --format '{{.Image}}' "$(sudo docker compose --env-file .env ps -q web-ui)")
OLD_HTTP_ID=$(sudo docker inspect --format '{{.Image}}' "$(sudo docker compose --env-file .env ps -q mcp)")
BACKUP="/var/backups/thelyn-before-$TAG-$(date +%Y%m%d-%H%M%S)"
sudo install -d -m 700 "$BACKUP"
sudo docker compose --env-file .env stop
sudo tar -cpf "$BACKUP/installation.tar" -C "$ROOT" .
if sudo test -d "$ROOT-uninstall"; then
  sudo tar -cpf "$BACKUP/owner-state.tar" -C "$ROOT-uninstall" .
fi
printf '%s\n%s\n' "$OLD_CORE_ID" "$OLD_HTTP_ID" | sudo tee "$BACKUP/previous-image-ids.txt" >/dev/null
for volume in $(sudo docker volume ls --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Name}}'); do
  sudo docker run --rm --network none --user 0:0 \
    --mount "type=volume,source=$volume,target=/state,readonly" \
    --entrypoint sh "$OLD_CORE_ID" -c 'tar -cpf - -C /state .' \
    | sudo tee "$BACKUP/$volume.tar" >/dev/null
  sudo tar -tf "$BACKUP/$volume.tar" >/dev/null
done
sudo sh -c 'cd "$1"; sha256sum *.tar previous-image-ids.txt > SHA256SUMS; sha256sum -c SHA256SUMS' sh "$BACKUP"
```

Keep the backup until the updated installation has been verified.

## 4. Upgrade the existing project, not a fresh installation

Continue in the same Bash session:

```bash
cd "$WORK/source"
sudo python3 scripts/upgrade_ce.py "$ROOT" --core-image "$CORE" --http-image "$HTTP"
cd "$ROOT"
sudo docker compose --env-file .env ps
```

The helper keeps the existing project, Web access mode, credentials, operator
account and persisted data. If you have an older direct HTTP deployment whose
mode is not yet recorded, add `--web-mode http`; for an HTTPS proxy use
`--web-mode https`. It retains a private manifest backup and prints its path.
On a supported standard systemd installation, this also provisions the
new independent update worker.

Sign in with the existing account; check the version in the Web UI, the
Thelyn Updates page, connected targets and the authenticated MCP connection.
Confirm the running container image IDs:

```bash
test "$(sudo docker inspect --format '{{.Image}}' "$(sudo docker compose --env-file .env ps -q web-ui)")" = "${IMAGES[1]}"
test "$(sudo docker inspect --format '{{.Image}}' "$(sudo docker compose --env-file .env ps -q mcp)")" = "${IMAGES[4]}"
```

Once the new UI and worker are installed, select the desired channel in
Settings. **Check now** refreshes metadata; **Update** installs a confirmed
newer public release only when you explicitly press it. Changing channels
does not install or downgrade anything.

## 5. Rollback if verification fails

Keep the previous images and your verified backup. For an image/configuration
rollback, restore the previous deployment manifests from the helper's retained
backup, rather than reinstalling. The helper prints the exact backup directory
(for example a directory beginning with `.thelyn-1.1-upgrade-` inside your
installation). Stop the project first and ensure there is no active update job.

```bash
cd "$ROOT"
# Replace with the exact path printed by the upgrade helper:
MANIFEST_BACKUP="$ROOT/.thelyn-1.1-upgrade-EXAMPLE"
sudo test -f "$MANIFEST_BACKUP/.env"
sudo test -f "$MANIFEST_BACKUP/web-compose.yaml"
sudo docker compose --env-file .env stop
sudo cp -p "$MANIFEST_BACKUP/.env" .env
sudo cp -p "$MANIFEST_BACKUP/web-compose.yaml" stack/web-ui/compose.yaml
sudo docker compose --env-file .env up -d --no-build --pull never
sudo docker compose --env-file .env ps
```

If the update introduced a new host worker or changed the installation's data
schema, restore the complete verified installation/ownership and volume backup
using the [recovery guide](PACKAGE-RECOVERY.md), rather than treating image
rollback as a data rollback. The standard worker's path/service names are based
on the installation directory, and any newly enabled worker must be stopped
before restoring the old deployment. On the standard systemd installation, the
worker name for your actual installation directory can be determined as follows:

```bash
ROOT=$(realpath "$ROOT")
SUFFIX=$(printf '%s' "$ROOT" | sha256sum | cut -c1-16)
sudo systemctl status "thelyn-ce-update-$SUFFIX.path" "thelyn-ce-update-$SUFFIX.service"
# If this worker was introduced by the upgrade and no update is running:
sudo systemctl disable --now "thelyn-ce-update-$SUFFIX.path"
```

Custom deployments should follow their
own backup and Compose upgrade procedure. Never remove the installation's volumes
as an ordinary update step.
