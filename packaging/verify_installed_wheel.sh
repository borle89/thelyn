#!/bin/sh
# Exercise a built Commander wheel in a fresh venv against local fixtures only.
set -eu
if [ "$#" -ne 1 ] || [ ! -f "$1" ]; then
    printf '%s\n' 'Usage: sh packaging/verify_installed_wheel.sh path/to/commander.whl' >&2
    exit 2
fi
case "$1" in
    *.whl) ;;
    *) printf '%s\n' 'Expected a local .whl file.' >&2; exit 2 ;;
esac
command -v openssl >/dev/null || { printf '%s\n' 'OpenSSL is required for the local TLS fixture.' >&2; exit 2; }
tests=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
sandbox=$(mktemp -d)
trap 'rm -rf -- "$sandbox"' EXIT
python3 -m venv "$sandbox/venv"
"$sandbox/venv/bin/python" -m pip --isolated install --disable-pip-version-check --no-index --no-deps "$1"
export COMMANDER_INSTALLED="$sandbox/venv/bin/homelab-commander-mcp"
export COMMANDER_PACKAGE_INSTALLED="$sandbox/venv/bin/commander-package"
unset PYTHONPATH PYTHONHOME
cd "$sandbox"
for fixture in test_commander_installed_joint.py test_proxmox_restore_installed_tls.py test_package_installed.py; do
    "$sandbox/venv/bin/python" -m unittest discover -s "$tests" -p "$fixture" -v
done
