#!/bin/sh
set -eu
candidate=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
repo="$tmp/repo"
mkdir -p "$repo/packaging/mcp" "$repo/packaging/agent" "$repo/src/homelab_commander" "$tmp/bin"
git -C "$repo" init -q
commit() {
    git -C "$repo" add -A
    git -C "$repo" -c user.name=Fixture -c user.email=fixture@example.test commit -qm "$1"
    git -C "$repo" rev-parse HEAD
}
printf 'FROM scratch\n' > "$repo/packaging/mcp/Dockerfile"
touch "$repo/pyproject.toml" "$repo/src/homelab_commander/server.py" \
      "$repo/src/homelab_commander/proxmox.py" "$repo/src/homelab_commander/credentials.py"
mcp=$(commit mcp)
rm -r "$repo/packaging/mcp" "$repo/pyproject.toml" "$repo/src/homelab_commander/"*.py
touch "$repo/src/homelab_commander/host_agent.py"
missing=$(commit 'agent missing recipe')
printf 'FROM scratch\n' > "$repo/packaging/agent/Dockerfile"
agent=$(commit agent)
cat > "$tmp/bin/docker" <<'STUB'
#!/bin/sh
set -eu
mcp_id=sha256:1111111111111111111111111111111111111111111111111111111111111111
agent_id=sha256:2222222222222222222222222222222222222222222222222222222222222222
case "$1/$2" in
  buildx/version) ;;
  buildx/build)
    while [ "$#" -gt 1 ]; do
      case "$1" in --iidfile) iid=$2 ;; --tag) tag=$2 ;; --label) label=$2 ;; esac
      shift
    done
    case "$tag" in
      */mcp:*) test -f "$1/src/homelab_commander/server.py"; test ! -f "$1/src/homelab_commander/host_agent.py"; id=$mcp_id ;;
      */agent:*) test ! -f "$1/src/homelab_commander/server.py"; test -f "$1/src/homelab_commander/host_agent.py"; id=$agent_id ;;
    esac
    test "$label" = "org.opencontainers.image.revision=${tag##*:}"
    printf '%s' "$id" > "$iid" ;;
  image/inspect)
    case "$*" in *agent:* ) test "${WRONG_AGENT:-0}" = 0 && id=$agent_id || id=$mcp_id ;; *) id=$mcp_id ;; esac
    printf '%s\n' "$id" ;;
  *) exit 99 ;;
esac
STUB
chmod +x "$tmp/bin/docker"
PATH="$tmp/bin:$PATH"; export PATH
sh "$candidate/build_local_images.sh" "$repo" "$mcp" "$agent" "$tmp/ok"
grep -qx "mcp_revision=$mcp" "$tmp/ok/images.txt"
grep -qx "agent_revision=$agent" "$tmp/ok/images.txt"
if WRONG_AGENT=1 sh "$candidate/build_local_images.sh" "$repo" "$mcp" "$agent" "$tmp/bad"; then exit 1; fi
test ! -e "$tmp/bad/images.txt"
if sh "$candidate/build_local_images.sh" "$repo" "$mcp" "$missing" "$tmp/missing" 2>"$tmp/error"; then exit 1; fi
grep -Fq "Build input absent (agent, $missing): packaging/agent/Dockerfile" "$tmp/error"
test ! -e "$tmp/missing/images.txt"
printf '%s\n' 'Split exact refs, image IDs, missing recipe, and atomic readiness fixture passed'
