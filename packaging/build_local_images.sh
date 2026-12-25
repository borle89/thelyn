#!/bin/sh
# Native Buildx, local Docker engine output only; no publication.
set -eu
[ "$#" -eq 4 ] || { echo "usage: $0 GIT_REPOSITORY MCP_COMMIT AGENT_COMMIT NEW_OUTPUT_DIR" >&2; exit 2; }
source_dir=$(cd "$1" && pwd)
mcp_revision=$2
agent_revision=$3
output=$4
case "$output" in /*) ;; *) output="$PWD/$output" ;; esac
for revision in "$mcp_revision" "$agent_revision"; do
    printf '%s\n' "$revision" | grep -Eq '^[0-9a-f]{40}$' || { echo 'expected full Git commit IDs' >&2; exit 2; }
    [ "$(git -C "$source_dir" cat-file -t "$revision")" = commit ] || { echo 'revision is not an available Git commit' >&2; exit 2; }
done
mkdir "$output"
scratch=$(mktemp -d "$output/.local-build.XXXXXXXX")
trap 'rm -rf "$scratch"' EXIT
trap 'exit 1' HUP INT TERM
for selected in mcp agent; do
    case "$selected" in mcp) revision=$mcp_revision ;; agent) revision=$agent_revision ;; esac
    mkdir "$scratch/$selected"
    git -C "$source_dir" archive "$revision" > "$scratch/$selected.tar"
    tar -xf "$scratch/$selected.tar" -C "$scratch/$selected"
    case "$selected" in
      mcp) requirements='pyproject.toml src/homelab_commander/server.py src/homelab_commander/proxmox.py src/homelab_commander/credentials.py' ;;
      agent) requirements='src/homelab_commander/host_agent.py' ;;
    esac
    for required in "packaging/$selected/Dockerfile" $requirements; do
        test -f "$scratch/$selected/$required" || {
            printf 'Build input absent (%s, %s): %s\n' "$selected" "$revision" "$required" >&2
            exit 1
        }
    done
done
docker buildx version >/dev/null
for selected in mcp agent; do
    case "$selected" in mcp) revision=$mcp_revision ;; agent) revision=$agent_revision ;; esac
    reference="homelab-commander-local/$selected:$revision"
    docker buildx build --load --file "$scratch/$selected/packaging/$selected/Dockerfile" \
        --label "org.opencontainers.image.revision=$revision" --tag "$reference" \
        --iidfile "$scratch/$selected.iid" "$scratch/$selected"
    actual=$(docker image inspect --format '{{.Id}}' "$reference")
    printf '%s\n' "$actual" | grep -Eq '^sha256:[0-9a-f]{64}$'
    test "$(cat "$scratch/$selected.iid")" = "$actual"
    printf '%s=%s\n%s_revision=%s\n' "$selected" "$actual" "$selected" "$revision" >> "$scratch/images.txt"
done
mv "$scratch/images.txt" "$output/images.txt"
printf 'Local images verified: %s\n' "$output/images.txt"
