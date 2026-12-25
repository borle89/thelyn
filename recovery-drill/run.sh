#!/bin/sh
set -eu

: "${DRILL_ID:?use a unique fixture-only ID}"
case "$DRILL_ID" in
  *[!a-z0-9-]*|'') exit 2 ;;
esac
test -f recovery-candidate/recovery/Dockerfile

prefix="rootine-recovery-drill-$DRILL_ID"
export DRILL_IMAGE="$prefix-app:fixture"
recovery="$prefix-recovery:fixture"
old="$prefix-old"
fresh="$prefix-fresh"
handoff="$prefix-handoff"
old_project="$prefix-old-project"
new_project="$prefix-new-project"
compose=recovery-drill/compose.yaml

old_compose() {
  DRILL_STATE="$old" DRILL_MODE=serve-old docker compose -p "$old_project" -f "$compose" "$@"
}
new_compose() {
  DRILL_STATE="$fresh" DRILL_MODE=serve-fresh docker compose -p "$new_project" -f "$compose" "$@"
}
cleanup() {
  old_compose down >/dev/null 2>&1 || true
  new_compose down >/dev/null 2>&1 || true
  docker volume rm "$old" "$fresh" "$handoff" >/dev/null 2>&1 || true
  docker image rm "$DRILL_IMAGE" "$recovery" >/dev/null 2>&1 || true
}
for n in "$old" "$fresh" "$handoff"; do
  if docker volume inspect "$n" >/dev/null 2>&1; then
    echo "fixture name already in use"
    exit 3
  fi
done
trap cleanup EXIT

docker build --tag "$recovery" recovery-candidate/recovery
docker build --build-arg "RECOVERY_BASE=$recovery" --tag "$DRILL_IMAGE" recovery-drill
docker volume create "$old"
docker volume create "$fresh"
docker volume create "$handoff"

docker run --rm --network none --volume "$old:/state" "$DRILL_IMAGE" initialize
old_compose up --detach --wait --wait-timeout 35
old_compose exec -T synthetic-commander python3 /usr/local/lib/recovery_drill_fixture.py check
docker run --rm --network none --volume "$old:/state:ro" \
  --volume "$handoff:/handoff" "$DRILL_IMAGE" export
old_compose down
test -z "$(old_compose ps --status running -q)"
echo "Original Compose project is offline; native SQLite export is available"

docker run --rm --network none --volume "$handoff:/handoff" \
  "$recovery" create /handoff/source /handoff/bundle
docker run --rm --network none --volume "$handoff:/handoff:ro" \
  "$recovery" verify /handoff/bundle
docker run --rm --network none --volume "$handoff:/handoff:ro" \
  --volume "$fresh:/fresh" "$recovery" restore /handoff/bundle /fresh/restored
docker run --rm --network none --volume "$fresh:/fresh" \
  --entrypoint /bin/sh "$recovery" -ec '
    test ! -e /fresh/settings.json && test ! -e /fresh/state.db
    mv /fresh/restored/settings.json /fresh/restored/state.db /fresh
  '

new_compose up --detach --wait --wait-timeout 35
new_compose exec -T synthetic-commander python3 /usr/local/lib/recovery_drill_fixture.py check
test -z "$(old_compose ps --status running -q)"
docker volume inspect "$old" >/dev/null
echo "Fresh isolated Compose project passed settings, SQLite quick_check and both row checks; old volume remains intact"
