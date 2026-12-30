"""Render enrollment and repair scripts; shared shell preamble is explicit."""
from .agent_release_naming import AGENT_RUNTIME_NAME
import re
from .agent_link_codec import _decode_link

_AGENT_COMMON_PREFIX = r'''
set -eu
umask 022
app=/opt/homelab-commander-agent
state=/var/lib/homelab-commander-agent
unit=/etc/systemd/system/homelab-commander-agent.service
updater_unit=/etc/systemd/system/homelab-commander-agent-update.service
updater_path=/etc/systemd/system/homelab-commander-agent-update.path
package_unit=/etc/systemd/system/homelab-commander-agent-packages.service
package_path=/etc/systemd/system/homelab-commander-agent-packages.path
systemd_run=/run/systemd/system
[ "$(id -u)" -eq 0 ] && [ -d "$systemd_run" ] || {
    echo 'Root and a running systemd are required.' >&2; exit 1;
}
'''

_AGENT_FRESH_PREP = r'''for path in "$app" "$state" "$unit" "$updater_unit" "$updater_path" "$package_unit" "$package_path"; do
    if [ -e "$path" ] || [ -L "$path" ]; then
        echo 'An existing agent installation or enrollment was found.' >&2; exit 1
    fi
done
if getent passwd "$agent_user" >/dev/null; then
    [ "$(id -u "$agent_user")" -ne 0 ] || {
        echo 'The Thelyn agent service account must not be root.' >&2; exit 1;
    }
fi
work=$(mktemp -d)
app_created=0 state_created=0 unit_created=0 updater_created=0 path_created=0 package_unit_created=0 package_path_created=0 enrolled=0 account_created=0
unit_tmp=
cleanup() {
    result=$?
    trap - EXIT
    if [ "$result" -ne 0 ]; then
        if [ "$package_path_created" -eq 1 ]; then
            systemctl disable --now "${package_path##*/}" >/dev/null 2>&1 || :
            rm -f -- "$package_path"
        fi
        if [ "$package_unit_created" -eq 1 ]; then rm -f -- "$package_unit"; fi
        if [ "$path_created" -eq 1 ]; then
            systemctl disable --now "${updater_path##*/}" >/dev/null 2>&1 || :
            rm -f -- "$updater_path"
        fi
        if [ "$unit_created" -eq 1 ]; then
            systemctl disable --now "${unit##*/}" >/dev/null 2>&1 || :
            rm -f -- "$unit"
        fi
        if [ "$updater_created" -eq 1 ]; then rm -f -- "$updater_unit"; fi
        if [ "$unit_created$updater_created$path_created$package_unit_created$package_path_created" != 00000 ]; then
            systemctl daemon-reload >/dev/null 2>&1 || :
        fi
        if [ "$state_created" -eq 1 ] && [ "$enrolled" -eq 0 ]; then rm -rf -- "$state"; fi
        if [ "$app_created" -eq 1 ]; then rm -rf -- "$app"; fi
        if [ "$account_created" -eq 1 ] && [ "$enrolled" -eq 0 ]; then
            userdel -- "$agent_user" >/dev/null 2>&1 || {
                echo 'Could not remove the newly created agent service account after failure.' >&2
            }
        fi
        if [ "$enrolled" -eq 1 ]; then
            echo 'Enrollment completed first; identity kept in the agent state directory.' >&2
        fi
    fi
    if [ -n "$unit_tmp" ]; then rm -f -- "$unit_tmp"; fi
    rm -rf -- "$work"
    exit "$result"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
'''

_AGENT_DOWNLOAD_CHECKS = r'''set --
if [ -n "$ca_pem" ]; then
    printf '%s\n' "$ca_pem" > "$work/server-ca.pem"
    set -- --cacert "$work/server-ca.pem"
fi
curl -q --fail --silent --show-error --proto '=https' --max-time 60 --location --proto-redir '=https' \
    "$@" --output "$work/agent" -- "$binary_url"
printf '%s  %s\n' "$digest" "$work/agent" | sha256sum --check --status || {
    echo 'Agent binary digest mismatch.' >&2; exit 1;
}
curl -q --fail --silent --show-error --proto '=https' --max-time 60 --location --proto-redir '=https' \
    "$@" --output "$work/updater" -- "$updater_url"
printf '%s  %s\n' "$updater_digest" "$work/updater" | sha256sum --check --status || {
    echo 'Agent updater binary digest mismatch.' >&2; exit 1;
}
case "$(uname -m)" in
    x86_64|amd64) release_platform=linux-amd64; elf_machine=3e00 ;;
    aarch64|arm64) release_platform=linux-arm64; elf_machine=b700 ;;
    *) echo 'Unsupported agent architecture.' >&2; exit 1 ;;
esac
for artifact in "$work/agent" "$work/updater"; do
    [ "$(od -An -v -tx1 -N6 "$artifact" | tr -d ' \n')" = 7f454c460201 ] &&
    [ "$(od -An -v -tx1 -j18 -N2 "$artifact" | tr -d ' \n')" = "$elf_machine" ] || {
        echo 'Agent package architecture mismatch.' >&2; exit 1;
    }
done
'''

_AGENT_FRESH_FINISH = r'''if ! getent passwd "$agent_user" >/dev/null; then
    command -v useradd >/dev/null && command -v userdel >/dev/null || {
        echo 'Linux account management commands are unavailable.' >&2; exit 1;
    }
    nologin=$(command -v nologin || command -v false || :)
    case "$nologin" in
        /*) ;;
        *) nologin=/bin/false ;;
    esac
    useradd --system --no-create-home --user-group --home-dir "$state" --shell "$nologin" -- "$agent_user" || {
        echo 'Could not create the Thelyn agent service account.' >&2; exit 1;
    }
    account_created=1
fi
agent_uid=$(id -u "$agent_user") || exit 1
[ "$agent_uid" -ne 0 ] || {
    echo 'The Thelyn agent service account must not be root.' >&2; exit 1;
}
mkdir -- "$app"
app_created=1
if [ "$account_created" -eq 1 ]; then
    printf '%s:%s\n' "$agent_user" "$agent_uid" > "$app/created-account"
fi
install -m 0755 "$work/agent" "$app/rootine-host-agent"
install -m 0755 "$work/updater" "$app/rootine-agent-updater"
mkdir -m 0700 -- "$state"
state_created=1
chown -- "$agent_user" "$state"
ca_option=
if [ -n "$ca_pem" ]; then
    install -m 0644 "$work/server-ca.pem" "$app/server-ca.pem"
    ca_option=" --ca-file $app/server-ca.pem"
    set -- --ca-file "$app/server-ca.pem"
else
    set --
fi
release_version=$(runuser -u "$agent_user" -- "$app/rootine-host-agent" --version)
case "$release_version" in
    ''|*[!A-Za-z0-9.-]*) echo 'Invalid agent release version.' >&2; exit 1 ;;
esac
[ "${#release_version}" -le 64 ] || exit 1
printf '%s\n' "$release_version" | grep -Eq '^v?[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.-]+)?$' || {
    echo 'The agent binary does not report an exact release version.' >&2; exit 1;
}
updater_version=$(runuser -u "$agent_user" -- "$app/rootine-agent-updater" --version)
[ "$release_version" = "$updater_version" ] || {
    echo 'Agent and updater are not from the same release version.' >&2; exit 1;
}
if [ -n "$inventory_version" ] && { [ "$inventory_version" != "$release_version" ] || [ "$inventory_platform" != "$release_platform" ]; }; then
    echo 'Agent artifact version or platform does not match the selected release inventory.' >&2; exit 1
fi
printf '{"schema_version":1,"version":"%s","platform":"%s","files":[{"path":"rootine-host-agent","sha256":"%s"}]}\n' \
    "$release_version" "$release_platform" "$digest" > "$app/owned-files.json"
printf '%s\n' "$pairing_code" | runuser -u "$agent_user" -- \
    "$app/rootine-host-agent" enroll --state "$state/identity.json" --server "$server" "$@"
unset pairing_code
enrolled=1
unit_tmp=$(mktemp "${unit}.XXXXXX")
cat > "$unit_tmp" <<UNIT
[Unit]
Description=Thelyn Host Agent
After=network-online.target
Wants=network-online.target

[Service]
User=$agent_user
ExecStart=$app/rootine-host-agent connect --state $state/identity.json --system-updater${ca_option}
Restart=on-failure

[Install]
WantedBy=multi-user.target
Alias=thelyn-agent.service
UNIT
chmod 0644 "$unit_tmp"
if ! ln -- "$unit_tmp" "$unit"; then
    rm -f -- "$unit_tmp"
    exit 1
fi
unit_created=1
rm -f -- "$unit_tmp"
unit_tmp=$(mktemp "${updater_unit}.XXXXXX")
printf '%s\n' "$updater_unit_template" > "$unit_tmp"
chmod 0644 "$unit_tmp"
ln -- "$unit_tmp" "$updater_unit"
updater_created=1
rm -f -- "$unit_tmp"
unit_tmp=$(mktemp "${updater_path}.XXXXXX")
printf '%s\n' "$updater_path_template" > "$unit_tmp"
chmod 0644 "$unit_tmp"
ln -- "$unit_tmp" "$updater_path"
path_created=1
rm -f -- "$unit_tmp"
unit_tmp=
package_inventory=''
if "$app/rootine-agent-updater" --supports-package-jobs >/dev/null 2>&1; then
    unit_tmp=$(mktemp "${package_unit}.XXXXXX")
    printf '%s\n' "$package_unit_template" > "$unit_tmp"
    chmod 0644 "$unit_tmp"
    ln -- "$unit_tmp" "$package_unit"
    package_unit_created=1
    rm -f -- "$unit_tmp"
    unit_tmp=$(mktemp "${package_path}.XXXXXX")
    printf '%s\n' "$package_path_template" > "$unit_tmp"
    chmod 0644 "$unit_tmp"
    ln -- "$unit_tmp" "$package_path"
    package_path_created=1
    rm -f -- "$unit_tmp"
    unit_tmp=
    package_unit_digest=$(sha256sum -- "$package_unit" | cut -d ' ' -f 1)
    package_path_digest=$(sha256sum -- "$package_path" | cut -d ' ' -f 1)
    package_inventory=$(printf ',{"path":"homelab-commander-agent-packages.service","sha256":"%s"},{"path":"homelab-commander-agent-packages.path","sha256":"%s"}' "$package_unit_digest" "$package_path_digest")
fi
agent_unit_digest=$(sha256sum -- "$unit" | cut -d ' ' -f 1)
updater_unit_digest=$(sha256sum -- "$updater_unit" | cut -d ' ' -f 1)
updater_path_digest=$(sha256sum -- "$updater_path" | cut -d ' ' -f 1)
printf '{"schema_version":1,"install_version":"%s","platform":"%s","files":[{"path":"rootine-agent-updater","sha256":"%s"},{"path":"homelab-commander-agent.service","sha256":"%s"},{"path":"homelab-commander-agent-update.service","sha256":"%s"},{"path":"homelab-commander-agent-update.path","sha256":"%s"}%s]}\n' \
    "$release_version" "$release_platform" "$updater_digest" "$agent_unit_digest" "$updater_unit_digest" "$updater_path_digest" "$package_inventory" > "$app/installer-files.json"
systemctl daemon-reload
systemctl enable --now "${unit##*/}" "${updater_path##*/}"
systemctl is-active --quiet "${unit##*/}"
systemctl is-active --quiet "${updater_path##*/}"
if [ "$package_path_created" -eq 1 ]; then
    systemctl enable --now "${package_path##*/}"
    systemctl is-active --quiet "${package_path##*/}"
fi
echo 'Agent and on-demand updater installed. Verify connected status in Thelyn.'
'''

_AGENT_REPAIR_PREP = r'''
[ -d "$app" ] && [ ! -L "$app" ] && [ -d "$state" ] && [ ! -L "$state" ] &&
[ -f "$state/identity.json" ] && [ ! -L "$state/identity.json" ] &&
[ -f "$unit" ] && [ ! -L "$unit" ] || {
    echo 'A complete existing agent installation is required.' >&2; exit 1;
}
[ "$(systemctl show -p User --value "${unit##*/}")" = "$agent_user" ] &&
[ "$(id -u "$agent_user")" -ne 0 ] || {
    echo 'The selected account does not match the existing agent service.' >&2; exit 1;
}
for path in "$app/rootine-host-agent" "$app/rootine-agent-updater" "$app/owned-files.json" "$app/installer-files.json" "$app/rootine-host-agent.new" "$app/rootine-agent-updater.new" "$package_unit" "$package_path" "$updater_unit" "$updater_path"; do
    [ ! -L "$path" ] && { [ ! -e "$path" ] || [ -f "$path" ]; } || {
        echo 'Unsafe installation path.' >&2; exit 1;
    }
done
[ ! -e "$app/rootine-host-agent.new" ] && [ ! -e "$app/rootine-agent-updater.new" ] || {
    echo 'A staging file already exists.' >&2; exit 1;
}
[ -f "$app/rootine-host-agent" ] && [ -f "$updater_unit" ] && [ -f "$updater_path" ] || {
    echo 'Existing agent updater configuration is incomplete.' >&2; exit 1;
}
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM
'''

_AGENT_REPAIR_FINISH = r'''
chmod 0755 "$work" "$work/agent" "$work/updater"
release_version=$(runuser -u "$agent_user" -- "$work/agent" --version)
updater_version=$(runuser -u "$agent_user" -- "$work/updater" --version)
printf '%s\n' "$release_version" | grep -Eq '^v?[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.-]+)?$' &&
[ "${#release_version}" -le 64 ] && [ "$release_version" = "$updater_version" ] || {
    echo 'Agent and updater release versions do not match.' >&2; exit 1;
}
if [ -n "$inventory_version" ] && { [ "$inventory_version" != "$release_version" ] || [ "$inventory_platform" != "$release_platform" ]; }; then
    echo 'Agent artifact version or platform does not match the selected release inventory.' >&2; exit 1
fi
"$work/updater" --supports-package-jobs >/dev/null 2>&1 || {
    echo 'The selected updater does not support package jobs.' >&2; exit 1;
}
# Do not interrupt a privileged job or replace a queued request.
for job in update-request.json package-request.json package-active.json; do
    [ ! -e "$state/$job" ] && [ ! -L "$state/$job" ] || {
        echo 'An updater or package job is pending.' >&2; exit 1;
    }
done
for service in homelab-commander-agent-update.service homelab-commander-agent-packages.service; do
    if systemctl is-active --quiet "$service"; then
        echo 'An updater or package job is active.' >&2; exit 1
    fi
done
mkdir "$work/backup"
files="$app/rootine-host-agent $app/rootine-agent-updater $app/owned-files.json $app/installer-files.json $package_unit $package_path"
i=0
for path in $files; do
    i=$((i + 1))
    if [ -e "$path" ]; then cp -p -- "$path" "$work/backup/$i"; fi
done
agent_active=0
systemctl is-active --quiet "${unit##*/}" && agent_active=1 || :
updater_active=0
systemctl is-active --quiet "${updater_path##*/}" && updater_active=1 || :
package_enabled=0
package_active=0
systemctl is-enabled --quiet "${package_path##*/}" && package_enabled=1 || :
systemctl is-active --quiet "${package_path##*/}" && package_active=1 || :
changed=0
rollback() {
    result=$?
    trap - EXIT
    if [ "$result" -ne 0 ] && [ "$changed" -eq 1 ]; then
        systemctl stop "${package_path##*/}" "${unit##*/}" >/dev/null 2>&1 || :
        i=0
        for path in $files; do
            i=$((i + 1))
            if [ -e "$work/backup/$i" ]; then cp -p -- "$work/backup/$i" "$path" || echo "Rollback failed: $path" >&2
            else rm -f -- "$path" || echo "Rollback failed: $path" >&2; fi
        done
        systemctl daemon-reload || echo 'Rollback daemon reload failed.' >&2
        if [ "$package_enabled" -eq 0 ]; then systemctl disable "${package_path##*/}" >/dev/null 2>&1 || :; fi
        if [ "$package_active" -eq 1 ]; then systemctl start "${package_path##*/}" || echo 'Rollback package path start failed.' >&2; fi
        if [ "$updater_active" -eq 1 ]; then systemctl start "${updater_path##*/}" || echo 'Rollback updater path start failed.' >&2; fi
        if [ "$agent_active" -eq 1 ]; then systemctl start "${unit##*/}" || echo 'Rollback agent start failed.' >&2; fi
        echo 'Upgrade failed; previous installation restored where possible.' >&2
    fi
    rm -f -- "$app/rootine-host-agent.new" "$app/rootine-agent-updater.new"
    rm -rf -- "$work"
    exit "$result"
}
trap rollback EXIT
changed=1
systemctl stop "${unit##*/}"
if [ "$updater_active" -eq 1 ]; then systemctl stop "${updater_path##*/}"; fi
if [ "$package_active" -eq 1 ]; then systemctl stop "${package_path##*/}"; fi
for job in update-request.json package-request.json package-active.json; do
    [ ! -e "$state/$job" ] && [ ! -L "$state/$job" ] || { echo 'A job appeared during shutdown.' >&2; exit 1; }
done
for service in homelab-commander-agent-update.service homelab-commander-agent-packages.service; do
    if systemctl is-active --quiet "$service"; then echo 'A job started during shutdown.' >&2; exit 1; fi
done
install -m 0755 "$work/agent" "$app/rootine-host-agent.new"
mv -f -- "$app/rootine-host-agent.new" "$app/rootine-host-agent"
install -m 0755 "$work/updater" "$app/rootine-agent-updater.new"
mv -f -- "$app/rootine-agent-updater.new" "$app/rootine-agent-updater"
printf '%s\n' "$package_unit_template" > "$package_unit"
printf '%s\n' "$package_path_template" > "$package_path"
chmod 0644 "$package_unit" "$package_path"
printf '{"schema_version":1,"version":"%s","platform":"%s","files":[{"path":"rootine-host-agent","sha256":"%s"}]}\n' "$release_version" "$release_platform" "$digest" > "$app/owned-files.json"
agent_unit_digest=$(sha256sum -- "$unit" | cut -d ' ' -f 1)
updater_unit_digest=$(sha256sum -- "$updater_unit" | cut -d ' ' -f 1)
updater_path_digest=$(sha256sum -- "$updater_path" | cut -d ' ' -f 1)
package_unit_digest=$(sha256sum -- "$package_unit" | cut -d ' ' -f 1)
package_path_digest=$(sha256sum -- "$package_path" | cut -d ' ' -f 1)
printf '{"schema_version":1,"install_version":"%s","platform":"%s","files":[{"path":"rootine-agent-updater","sha256":"%s"},{"path":"homelab-commander-agent.service","sha256":"%s"},{"path":"homelab-commander-agent-update.service","sha256":"%s"},{"path":"homelab-commander-agent-update.path","sha256":"%s"},{"path":"homelab-commander-agent-packages.service","sha256":"%s"},{"path":"homelab-commander-agent-packages.path","sha256":"%s"}]}\n' "$release_version" "$release_platform" "$updater_digest" "$agent_unit_digest" "$updater_unit_digest" "$updater_path_digest" "$package_unit_digest" "$package_path_digest" > "$app/installer-files.json"
systemctl daemon-reload
if [ "$updater_active" -eq 1 ]; then systemctl start "${updater_path##*/}"; fi
systemctl start "${unit##*/}"
systemctl enable --now "${package_path##*/}"
systemctl is-active --quiet "${unit##*/}"
systemctl is-active --quiet "${package_path##*/}"
echo 'Agent and package worker upgraded. Verify connected status in Thelyn.'
'''

# Explicit, shared script phases; both assembled strings match accepted 1.1.1.
_AGENT_BOOTSTRAP = _AGENT_COMMON_PREFIX + _AGENT_FRESH_PREP + _AGENT_DOWNLOAD_CHECKS + _AGENT_FRESH_FINISH
_AGENT_REPAIR = _AGENT_COMMON_PREFIX + _AGENT_REPAIR_PREP + _AGENT_DOWNLOAD_CHECKS + _AGENT_REPAIR_FINISH


def render_agent_install(*, server, bundle_url, digest, updater_url, updater_digest,
                         user, ca_pem, code=None, inventory=None, repair=False):
    from shlex import quote
    from urllib.parse import urlsplit
    for value, must_origin in ((server, True), (bundle_url, False), (updater_url, False)):
        if not isinstance(value, str) or any(c.isspace() for c in value):
            raise ValueError("invalid agent URL")
        u = urlsplit(value)
        if (u.scheme not in ("http", "https") or not u.hostname or u.username is not None
                or u.password is not None or u.query or u.fragment or u.port == 0
                or (must_origin and u.path not in ("", "/"))
                or (not must_origin and (u.scheme != "https" or u.path in ("", "/") or u.path.endswith("/")))):
            raise ValueError("invalid agent URL")
    if any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
           for value in (digest, updater_digest)):
        raise ValueError("invalid agent or updater binary SHA-256")
    if bundle_url == updater_url or digest == updater_digest:
        raise ValueError("the agent and updater must be two distinct artifacts")
    if not isinstance(user, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,62}", user):
        raise ValueError("invalid service account")
    if ca_pem and ("-----BEGIN CERTIFICATE-----" not in ca_pem or "PRIVATE KEY" in ca_pem):
        raise ValueError("expected a public CA certificate")
    if not repair:
        _decode_link(code, 32)
    ca_pem = ca_pem or ""
    delimiter = "THELYN_AGENT_INSTALL"
    while delimiter in ca_pem.splitlines():
        delimiter += "_"
    settings = dict(server=server, binary_url=bundle_url, digest=digest,
                    updater_url=updater_url, updater_digest=updater_digest,
                    agent_user=("thelyn-agent" if user == "rootine-agent" and not repair else user), ca_pem=ca_pem, pairing_code=code or "")
    # V1 runtime names remain fixed for repair/rollback with released workers.
    settings.update(inventory_version="", inventory_platform="")
    # Fixed release packaging definitions; never request-selected content.
    settings["updater_unit_template"] = '[Unit]\nDescription=Apply one explicitly staged Thelyn Host Agent update\n\n[Service]\nType=oneshot\nExecStart=/opt/homelab-commander-agent/rootine-agent-updater --system-worker\nExecStopPost=/opt/homelab-commander-agent/rootine-agent-updater --system-recover\nTimeoutStartSec=90\nTimeoutStopSec=45'
    settings["updater_path_template"] = '[Unit]\nDescription=Trigger the Thelyn Host Agent updater for a staged request\n\n[Path]\nPathExists=/var/lib/homelab-commander-agent/update-request.json\nUnit=homelab-commander-agent-update.service\n\n[Install]\nWantedBy=multi-user.target'
    settings["package_unit_template"] = '[Unit]\nDescription=Apply one explicitly staged Thelyn host package job\n\n[Service]\nType=oneshot\nExecStart=/opt/homelab-commander-agent/rootine-agent-updater --system-packages\nTimeoutStartSec=30min'
    settings["package_path_template"] = '[Unit]\nDescription=Trigger the host package job worker\n\n[Path]\nPathExists=/var/lib/homelab-commander-agent/package-request.json\nPathExists=/var/lib/homelab-commander-agent/package-active.json\nUnit=homelab-commander-agent-packages.service\n\n[Install]\nWantedBy=multi-user.target'
    if inventory is not None:
        if (not isinstance(inventory, dict)
                or set(inventory) != {"schema_version", "version", "platform", "files"}
                or type(inventory["schema_version"]) is not int or inventory["schema_version"] != 1
                or not isinstance(inventory["version"], str) or len(inventory["version"]) > 64
                or not re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?", inventory["version"])
                or inventory["platform"] not in ("linux-amd64", "linux-arm64")
                or inventory["files"] != [{"path": AGENT_RUNTIME_NAME, "sha256": digest}]):
            raise ValueError("invalid selected agent release inventory")
        settings.update(inventory_version=inventory["version"], inventory_platform=inventory["platform"])
    assignments = "\n".join(f"{key}={quote(value)}" for key, value in settings.items())
    script = _AGENT_REPAIR if repair else _AGENT_BOOTSTRAP
    return f"sudo sh <<'{delimiter}'\n{assignments}\n{script}{delimiter}\n"
