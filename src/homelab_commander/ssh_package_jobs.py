"""Durable, on-demand package jobs over managed SSH."""
import base64
import hashlib
import json
import re
import shlex

from . import ssh_packages

from . import host_client


def _digest(request):
    body = {key: request[key] for key in ("job_id", "action", "all", "packages")}
    return hashlib.sha256(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _run(alias, profile, script, *, max_reply=8192):
    try:
        raw = host_client._exchange(host_client._managed_argv(alias, profile, script), b"", decode=False, max_reply=max_reply)
        return raw.decode("utf-8").strip().splitlines()
    except (OSError, ValueError, UnicodeError, TimeoutError, host_client.subprocess.TimeoutExpired):
        raise host_client.HostClientError("Host package job status unavailable") from None


# A job directory is reserved atomically before a detached worker is started. An
# interrupted reservation is deliberately never retried automatically: whether
# it launched is unknown, and running twice would violate job idempotence.
_ROOT = 'base="$HOME/.local/state/homelab-commander/package-jobs"; umask 077; mkdir -p "$base" || exit 1; '


def start(alias, profile, request):
    if request["action"] == "apply":
        return _start_apply(alias, profile, request)
    job, digest = request["job_id"], _digest(request)
    worker = r'''dir=$1
printf 'running\n' > "$dir/status.tmp" && mv "$dir/status.tmp" "$dir/status" || exit 1
manager=unknown
if [ -r /etc/os-release ]; then
    id=$( . /etc/os-release; printf '%s %s' "$ID" "$ID_LIKE" )
    for word in $id; do
        case "$word" in debian|ubuntu) manager=apt; break;; fedora|rhel|centos|rocky|almalinux) manager=dnf; break;; alpine) manager=apk; break;; esac
    done
fi
export LC_ALL=C LANG=C DEBIAN_FRONTEND=noninteractive
case "$manager" in
    apt) apt-get -o APT::Update::Error-Mode=any update >/dev/null 2>&1; rc=$?;;
    dnf) dnf -y makecache --refresh >/dev/null 2>&1; rc=$?;;
    apk) apk update >/dev/null 2>&1; rc=$?;;
    *) rc=-1;;
esac
status=failed
[ "$rc" = 0 ] && status=refreshed
[ "$manager" = unknown ] && status=unsupported
printf '%s\n%s\n%s\n' "$status" "$manager" "$rc" > "$dir/status.tmp" && mv "$dir/status.tmp" "$dir/status"
'''
    encoded = base64.b64encode(worker.encode()).decode()
    script = (_ROOT + f'dir="$base/{job}"; '
              f'if mkdir "$dir" 2>/dev/null; then printf "%s\\n" {digest} > "$dir/digest" || exit 1; '
              f'printf "queued\\n" > "$dir/status" || exit 1; '
              f'printf %s {encoded} | base64 -d > "$dir/worker" || exit 1; '
              'nohup sh "$dir/worker" "$dir" </dev/null >/dev/null 2>&1 & '
              'else [ -f "$dir/digest" ] && [ "$(cat "$dir/digest")" = ' + digest + ' ] || exit 2; fi; printf "accepted\\n"')
    if _run(alias, profile, script) != ["accepted"]:
        raise host_client.HostClientError("Host package job acceptance unknown")
    return {"status": "accepted", "job_id": job}


def status(alias, profile, job, offset=0):
    script = _ROOT + f'dir="$base/{job}"; [ -f "$dir/digest" ] && [ -f "$dir/status" ] || exit 1; cat "$dir/digest"; sed -n "1,4p" "$dir/status"'
    lines = _run(alias, profile, script)
    if len(lines) >= 2 and lines[1].startswith("apply_"):
        if len(lines) == 5 and lines[1:3] == ["apply_terminal", "result"]:
            first = 5
            while True:
                page = _run(alias, profile, _ROOT + f'dir="$base/{job}"; sed -n "{first},{first + 49}p" "$dir/status"', max_reply=65536)
                lines.extend(page)
                if len(page) < 50:
                    break
                first += 50
        result = _apply_status(job, lines)
        changes = result["changes"]
        result["changes"] = changes[offset:offset + 100]
        result["truncated"] = offset + 100 < len(changes)
        result["next_offset"] = offset + 100 if result["truncated"] else None
        return result
    if len(lines) not in (2, 4) or len(lines[0]) != 64 or any(c not in "0123456789abcdef" for c in lines[0]):
        raise host_client.HostClientError("Host package job result not confirmed")
    state = lines[1]
    if len(lines) == 2 and state in ("queued", "running"):
        manager, code = "", -1
    elif len(lines) == 4 and state in ("refreshed", "failed", "unsupported") and lines[2] in ("apt", "dnf", "apk", "unknown"):
        manager = "" if lines[2] == "unknown" else lines[2]
        try:
            code = int(lines[3])
        except ValueError:
            raise host_client.HostClientError("Host package job result not confirmed") from None
    else:
        raise host_client.HostClientError("Host package job result not confirmed")
    return {"request_digest": lines[0], "job_id": job, "action": "refresh", "manager": manager,
            "status": state, "exit_code": code, "changes": [], "changed": 0, "not_applied": 0,
            "unconfirmed": 0, "truncated": False, "reboot": "not_checked"}


def _start_apply(alias, profile, request):
    job, digest = request["job_id"], _digest(request)
    lookup = (_ROOT + f'dir="$base/{job}"; if [ ! -d "$dir" ]; then printf "missing\\n"; '
              f'elif [ -f "$dir/digest" ] && [ "$(cat "$dir/digest")" = {digest} ]; '
              'then printf "existing\\n"; else printf "conflict\\n"; fi')
    existing = _run(alias, profile, lookup)
    if existing == ["existing"]:
        return {"status": "accepted", "job_id": job}
    if existing != ["missing"]:
        raise host_client.HostClientError("Host package job acceptance unknown")
    report = ssh_packages.check(alias, profile, full=True, provenance=False)
    if report.get("status") != "checked_cached" or report.get("truncated"):
        raise host_client.HostClientError("Host package candidates unavailable")
    known = {row["name"]: row for row in report["packages"]}
    names = sorted(known) if request["all"] else request["packages"]
    name_pattern = r"[A-Za-z0-9][A-Za-z0-9+_.:-]{0,159}"
    if (any(not re.fullmatch(name_pattern, n) or n not in known for n in names)
            or any(not re.fullmatch(r"[A-Za-z0-9.+:~_-]{1,180}", known[n]["available_version"]) for n in names)):
        raise host_client.HostClientError("Host package selection is not a valid candidate")
    manager = report["manager"]
    if manager not in ("apt", "dnf", "apk"):
        raise host_client.HostClientError("Host package candidates unavailable")
    rows = "\n".join(n + " " + known[n]["available_version"] for n in names)
    args = " ".join(shlex.quote(n) for n in names)
    commands = {"apt": "apt-get -y --only-upgrade install " + args,
                "dnf": "dnf -y upgrade " + args,
                "apk": "apk upgrade " + args}
    worker = r'''dir=$1
manager=MANAGER
actual=unknown
if [ -r /etc/os-release ]; then
 identities=$( . /etc/os-release; printf '%s %s' "$ID" "$ID_LIKE" )
 for identity in $identities; do
  case "$identity" in debian|ubuntu) actual=apt; break;; fedora|rhel|centos|rocky|almalinux) actual=dnf; break;; alpine) actual=apk; break;; esac
 done
fi
if [ "$actual" != "$manager" ]; then
 printf 'apply_terminal\ncandidate_unavailable\n%s\n-1\n' "$manager" > "$dir/status.tmp"
 mv "$dir/status.tmp" "$dir/status"; exit
fi
export LC_ALL=C LANG=C DEBIAN_FRONTEND=noninteractive
printf 'apply_running\n%s\n' "$manager" > "$dir/status.tmp" && mv "$dir/status.tmp" "$dir/status" || exit 1
version() {
 case "$manager" in
 apt) v=$(dpkg-query -W '-f=${Version}' "$1" 2>/dev/null) || return 1;;
 dnf) v=$(rpm -q --qf '%{EPOCHNUM}:%{VERSION}-%{RELEASE}' "$1" 2>/dev/null) || return 1;;
 apk) v=$(apk info -v "$1" 2>/dev/null) || return 1; case "$v" in "$1"-*) v=${v#"$1"-};; *) return 1;; esac;;
 esac
 case "$v" in ''|*[!A-Za-z0-9.+:~_-]*) return 1;; esac
 [ ${#v} -le 180 ] || return 1
 printf '%s' "$v"
}
cat > "$dir/candidates" <<'HC_CANDIDATES'
ROWS
HC_CANDIDATES
: > "$dir/before"
while read -r name candidate; do
 [ -n "$name" ] || continue
 before=$(version "$name") || { printf 'apply_terminal\ncandidate_unavailable\n%s\n-1\n' "$manager" > "$dir/status.tmp"; mv "$dir/status.tmp" "$dir/status"; exit; }
 printf '%s %s %s\n' "$name" "$candidate" "$before" >> "$dir/before"
done < "$dir/candidates"
if [ ! -s "$dir/before" ]; then
 printf 'apply_terminal\nno_change\n%s\n0\n' "$manager" > "$dir/status.tmp"; mv "$dir/status.tmp" "$dir/status"; exit
fi
COMMAND >/dev/null 2>&1; rc=$?
printf 'apply_terminal\nresult\n%s\n%s\n' "$manager" "$rc" > "$dir/status.tmp"
while read -r name candidate before; do
 after=$(version "$name") || after=-
 printf '%s %s %s %s\n' "$name" "$before" "$candidate" "$after" >> "$dir/status.tmp"
done < "$dir/before"
mv "$dir/status.tmp" "$dir/status"
'''.replace("MANAGER", manager).replace("ROWS", rows).replace("COMMAND", commands[manager])
    job, digest = request["job_id"], _digest(request)
    encoded = base64.b64encode(worker.encode()).decode()
    script = (_ROOT + f'dir="$base/{job}"; '
              f'if mkdir "$dir" 2>/dev/null; then printf "%s\n" {digest} > "$dir/digest" || exit 1; '
              f'printf "apply_queued\n{manager}\n" > "$dir/status" || exit 1; '
              f'printf %s {encoded} | base64 -d > "$dir/worker" || exit 1; '
              'nohup sh "$dir/worker" "$dir" </dev/null >/dev/null 2>&1 & '
              'else [ -f "$dir/digest" ] && [ "$(cat "$dir/digest")" = ' + digest + ' ] || exit 2; fi; printf "accepted\n"')
    if _run(alias, profile, script) != ["accepted"]:
        raise host_client.HostClientError("Host package job acceptance unknown")
    return {"status": "accepted", "job_id": job}


def _apply_status(job, lines):
    try:
        digest, state = lines[:2]
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError
        result = {"request_digest": digest, "job_id": job, "action": "apply", "manager": "",
                  "status": "", "exit_code": -1, "changes": [], "changed": 0, "not_applied": 0,
                  "unconfirmed": 0, "truncated": False, "reboot": "not_checked"}
        if state in ("apply_queued", "apply_running") and len(lines) == 3:
            result.update(status=state[6:], manager=lines[2])
        elif state == "apply_terminal" and len(lines) >= 5:
            result.update(status=lines[2], manager=lines[3], exit_code=int(lines[4]))
            if result["status"] == "result":
                seen = set()
                for line in lines[5:]:
                    name, before, candidate, after = line.split(" ")
                    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.:-]{0,159}", name)
                            or name in seen or any(not re.fullmatch(r"[A-Za-z0-9.+:~_-]{1,180}", v)
                                                   for v in (before, candidate))
                            or (after != "-" and not re.fullmatch(r"[A-Za-z0-9.+:~_-]{1,180}", after))):
                        raise ValueError
                    seen.add(name)
                    norm = lambda value: value.removeprefix("0:")
                    if after == "-":
                        after, state = "", "unconfirmed"
                        result["unconfirmed"] += 1
                    elif norm(after) == norm(before):
                        state = "not_applied"
                        result["not_applied"] += 1
                    elif norm(after) == norm(candidate):
                        state = "applied"
                        result["changed"] += 1
                    else:
                        state = "changed_unconfirmed"
                        result["unconfirmed"] += 1
                    result["changes"].append(dict(name=name, before=before, candidate=candidate, after=after, status=state))
                if not result["changes"]:
                    raise ValueError
                result["status"] = ("unconfirmed" if result["unconfirmed"] else "failed" if result["exit_code"] else
                                    "not_applied" if not result["changed"] else "partial" if result["not_applied"] else "applied")
            elif result["status"] not in ("candidate_unavailable", "no_change") or len(lines) != 5:
                raise ValueError
        else:
            raise ValueError
        if result["manager"] not in ("apt", "dnf", "apk"):
            raise ValueError
        return result
    except (ValueError, IndexError):
        raise host_client.HostClientError("Host package job result not confirmed") from None
