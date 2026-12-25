#!/bin/sh
set -eu
: "${DRILL_ID:?fixture identifier required}"
case "$DRILL_ID" in (*[!a-z0-9-]*|'') exit 2 ;; esac
prefix="rootine-core-drill-$DRILL_ID"
# The CI checkout and packages must be the exact reviewed sources.
test "$(git -C core-candidate rev-parse HEAD)" = "$(git rev-parse HEAD)"
test "$(git -C recovery-candidate rev-parse HEAD)" = "$(git rev-parse HEAD)"
export COMMANDER_MCP_IMAGE="$prefix:core"
recovery="$prefix:recovery"
old="$prefix-old-config"
blank="$prefix-blank-config"
fresh="$prefix-new-config"
handoff="$prefix-handoff"
invoke() {
  project=$1 directory=$2; shift 2
  env -i PATH="$PATH" HOME="$HOME" DOCKER_CONFIG="${DOCKER_CONFIG:-$HOME/.docker}" \
    COMMANDER_MCP_IMAGE="$COMMANDER_MCP_IMAGE" COMMANDER_CONFIG_DIR=/unused-fixture-path \
    DRILL_CONFIG_VOLUME="$directory" "$@"
}
compose() {
  project=$1 directory=$2; shift 2
  invoke "$project" "$directory" docker compose -p "$prefix-$project" \
    -f core-candidate/packaging/compose.mcp.yaml -f "$PWD/recovery-core-drill/compose.yaml" "$@"
}
probe() {
  presence=$1 project=$2 directory=$3; shift 3
  invoke "$project" "$directory" python3 recovery-core-drill/probe.py "$presence" \
    docker compose -p "$prefix-$project" -f core-candidate/packaging/compose.mcp.yaml \
      -f "$PWD/recovery-core-drill/compose.yaml" "$@"
}
for p in old blank new; do
  test -z "$(docker ps -aq --filter "label=com.docker.compose.project=$prefix-$p")"
  test -z "$(docker volume ls -q --filter "label=com.docker.compose.project=$prefix-$p")"
done
for v in "$old" "$blank" "$fresh" "$handoff"; do
  if docker volume inspect "$v" >/dev/null 2>&1; then exit 3; fi
done
cleanup() {
  compose old "$old" down -v >/dev/null 2>&1 || true
  compose blank "$blank" down -v >/dev/null 2>&1 || true
  compose new "$fresh" down -v >/dev/null 2>&1 || true
  docker volume rm "$old" "$blank" "$fresh" "$handoff" >/dev/null 2>&1 || true
  docker image rm "$COMMANDER_MCP_IMAGE" "$recovery" >/dev/null 2>&1 || true
}
trap cleanup EXIT
docker build -t "$COMMANDER_MCP_IMAGE" --label "org.opencontainers.image.revision=$(git -C core-candidate rev-parse HEAD)" -f core-candidate/packaging/mcp/Dockerfile core-candidate
docker build -t "$recovery" recovery-candidate/recovery
# Verify actual installed sender and receiver modules on the exact packaged images.
docker run --rm --network none --entrypoint python3 "$COMMANDER_MCP_IMAGE" /usr/local/lib/turnback/backup_delivery.py --help
docker run --rm --network none --entrypoint python3 "$COMMANDER_MCP_IMAGE" -m homelab_commander.turnback_scheduler --help
docker run --rm --network none -i --entrypoint /bin/sh "$COMMANDER_MCP_IMAGE" -ec '
  mkdir /tmp/delivery-fixture
  cp /usr/local/lib/turnback/*.py /tmp/delivery-fixture/
  cat > /tmp/delivery-fixture/test_backup_delivery.py
  python3 -m unittest discover -s /tmp/delivery-fixture -v
' < recovery/test_backup_delivery.py
docker run --rm --network none --entrypoint python3 "$recovery" /usr/local/lib/backup_delivery.py --help
# Verify packaged Core UI + scheduler + actual receiver in isolated loopback.
tar -cf - tests/test_web_ui_turnback.py recovery/test_backup_delivery.py |
  docker run --rm --network none -i --entrypoint /bin/sh "$COMMANDER_MCP_IMAGE" -ec '
    mkdir /tmp/ui-fixture
    cd /tmp/ui-fixture
    tar -xf -
    cp /usr/local/lib/turnback/*.py recovery/
    python3 -m unittest discover -s tests -p test_web_ui_turnback.py -v
  '
for v in "$old" "$blank" "$fresh" "$handoff"; do docker volume create "$v" >/dev/null; done
printf '%s\n' '{"url":"https://disconnected-fixture.invalid:8006","credential_ref":"not-used-in-this-drill"}' |
  docker run --rm -i --network none -v "$old:/config" --entrypoint /bin/sh \
    "$recovery" -ec 'cat >/config/proxmox.json; chmod 644 /config/proxmox.json'
probe absent blank "$blank" run --rm --no-deps -T mcp
compose old "$old" up -d --wait --wait-timeout 20
test -n "$(compose old "$old" ps --status running -q)"
probe present old "$old" exec -T mcp homelab-commander-mcp
compose old "$old" down
test -z "$(compose old "$old" ps --status running -q)"
echo "Original packaged Thelyn Core is offline"
docker run --rm --network none -v "$old:/source:ro" -v "$handoff:/handoff" \
  "$recovery" create /source /handoff/bundle
docker run --rm --network none -v "$handoff:/handoff:ro" \
  "$recovery" verify /handoff/bundle
docker run --rm --network none -v "$handoff:/handoff:ro" -v "$fresh:/fresh" \
  "$recovery" restore /handoff/bundle /fresh/restored
# Stage just the nonsecret fixture into Core's read-only config mount. This
# is not a permission recipe for real credentials.
docker run --rm --network none -v "$fresh:/fresh" -v "$old:/old:ro" \
  --entrypoint /bin/sh "$recovery" -ec '
    test ! -e /fresh/proxmox.json
    cmp /old/proxmox.json /fresh/restored/proxmox.json
    cp /fresh/restored/proxmox.json /fresh/proxmox.json
    chmod 644 /fresh/proxmox.json
  '
compose new "$fresh" up -d --wait --wait-timeout 20
probe present new "$fresh" exec -T mcp homelab-commander-mcp
test -z "$(compose old "$old" ps --status running -q)"
echo "Fresh Core read the restored configuration through normal MCP stdio; no target contacted"

# Extended application state drill, again isolated from production.
sh recovery-core-drill/run_full.sh "$COMMANDER_MCP_IMAGE" "$recovery" "$prefix"
