#!/bin/sh
set -eu
core=$1
recovery=$2
prefix=$3-full
old=$prefix-old
fresh=$prefix-fresh
handoff=$prefix-handoff
receiver=$prefix-receiver
original=$prefix-original
replacement=$prefix-replacement
revision=$(git rev-parse HEAD)
identity=$(docker image inspect --format '{{.Id}}' "$core")
case "$identity" in sha256:*) ;; *) exit 2 ;; esac
test "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$identity")" = "$revision"
for volume in "$old" "$fresh" "$handoff" "$receiver"; do
  if docker volume inspect "$volume" >/dev/null 2>&1; then exit 3; fi
done
for container in "$original" "$replacement"; do
  if docker container inspect "$container" >/dev/null 2>&1; then exit 3; fi
done
cleanup() {
  docker rm -f "$original" "$replacement" >/dev/null 2>&1 || true
  docker volume rm "$old" "$fresh" "$handoff" "$receiver" >/dev/null 2>&1 || true
}
trap cleanup EXIT
for volume in "$old" "$fresh" "$handoff" "$receiver"; do docker volume create "$volume" >/dev/null; done
# Assign ownership only to freshly created disposable fixture volumes.
docker run --rm --network none --user 0:0 --entrypoint /bin/sh \
  -v "$old:/fixture" -v "$fresh:/fresh" -v "$handoff:/handoff" -v "$receiver:/backup" "$recovery" -ec '
  chown 10001:10001 /fixture /fresh /handoff /backup
  chmod 700 /fixture /fresh /handoff /backup
'
# The receiver key and passphrase never enter the original or replacement Core.
docker run --rm --network none --user 10001:10001 --entrypoint python3 \
  -v "$receiver:/backup" -v "$handoff:/handoff" "$recovery" -c '
import sys, os, shutil
from pathlib import Path
sys.path.insert(0, "/usr/local/lib")
import encrypted_recovery
os.umask(0o077)
root = Path("/backup")
(root / "generations").mkdir()
encrypted_recovery.init_keypair(root / "keys", "fixture-backup-passphrase")
shutil.copyfile(root / "keys/recipient.pem", "/handoff/recipient.pem")
'
# Original exact locally built OCI image; fixture source and public handoff only.
docker run --rm --name "$original" --network none --pull never -i --user 10001:10001 \
  --entrypoint /bin/sh -e DRILL_IMAGE_ID="$identity" -e DRILL_REVISION="$revision" \
  -v "$old:/fixture" -v "$handoff:/handoff" "$identity" -ec '
  cat > /tmp/full_fixture.py
  python3 /tmp/full_fixture.py prepare
' < recovery-core-drill/full_fixture.py
if docker container inspect "$original" >/dev/null 2>&1; then exit 4; fi
echo "Original exact-image Core is absent; recovering with its source volume disconnected."
# Independent receiver admits the encrypted bytes, then operator explicitly
# provides the fixture passphrase and restores into a fresh filesystem.
docker run --rm --network none --user 10001:10001 --entrypoint python3 \
  -v "$receiver:/backup" -v "$handoff:/handoff:ro" -v "$fresh:/fixture" "$recovery" -c '
import sys
from pathlib import Path
sys.path.insert(0, "/usr/local/lib")
import backup_delivery, encrypted_recovery
root = Path("/backup")
destination = Path("/fixture/state")
assert not destination.exists()
with Path("/handoff/full.cms").open("rb") as stream:
    receipt = backup_delivery.receive(root, Path("/handoff/full.sha256").read_text(), stream)
count = encrypted_recovery.restore(root / "generations" / receipt["generation"], root / "keys",
                                   "fixture-backup-passphrase", destination)
print("Independent encrypted recovery succeeded:", count, "entries.")
'
# Exact immutable local ID again, no old source, keypair or handoff volume.
# This tests local image identity/revision, NOT official vendor signatures.
test "$(docker image inspect --format '{{.Id}}' "$identity")" = "$identity"
docker run --rm --name "$replacement" --network none --pull never -i --user 10001:10001 \
  --entrypoint /bin/sh -e DRILL_IMAGE_ID="$identity" -e DRILL_REVISION="$revision" \
  -v "$fresh:/fixture" "$identity" -ec '
  cat > /tmp/full_fixture.py
  python3 /tmp/full_fixture.py verify
' < recovery-core-drill/full_fixture.py
if docker container inspect "$original" >/dev/null 2>&1; then exit 4; fi
echo "Exact immutable image ID/revision, native SQLite state, config and protected synthetic credential verified."
