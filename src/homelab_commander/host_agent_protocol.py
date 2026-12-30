"""Pure host-agent request and response protocol; no transport or execution."""
from __future__ import annotations

from .agent_release_naming import AGENT_RUNTIME_NAME

import json
import re
from .gitea import GiteaError
from . import agent_observation

_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")

_UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,242}\.service")

class HostClientError(GiteaError):
    """Fixed errors; no endpoints, SSH output, or internals."""

def _validated_health(target, report):
    from .agent_update import version_health

    if not version_health(report) and (set(report) != {"status", "protocol"} or report["status"] != "ok"
            or type(report["protocol"]) is not int or report["protocol"] != 1):
        raise HostClientError("Host-agent health response not confirmed")
    return {"target": target, **report}

def _valid_host_logs(args):
    return (set(args) <= {"target", "unit", "lines", "since_minutes"}
            and isinstance(args.get("target"), str) and _MANAGED_ALIAS.fullmatch(args["target"]) is not None
            and ("unit" not in args or (isinstance(args["unit"], str) and _UNIT.fullmatch(args["unit"]) is not None))
            and type(args.get("lines", 20)) is int and 1 <= args.get("lines", 20) <= 100
            and ("since_minutes" not in args or (type(args["since_minutes"]) is int
                                                  and 1 <= args["since_minutes"] <= 10080)))

def _binary_flag(value, expected):
    return type(value) in (bool, int) and value == expected

def _qga_journal(raw):
    # Proxmox qm prints a guest-exec status JSON object. Proxmox itself decodes
    # guest-agent stdout/stderr; PID-only output means no result was confirmed.
    try:
        result = json.loads(raw)
    except (ValueError, RecursionError):
        raise HostClientError("Invalid QEMU guest journal response") from None
    if not isinstance(result, dict):
        raise HostClientError("Invalid QEMU guest journal response")
    if not _binary_flag(result.get("exited"), 1):
        raise HostClientError("QEMU guest journal did not complete")
    if type(result.get("exitcode")) is not int or result["exitcode"] != 0 or "signal" in result:
        raise HostClientError("QEMU guest journal command failed")
    if any(not _binary_flag(result.get(key, 0), 0) for key in ("out-truncated", "err-truncated")):
        raise HostClientError("QEMU guest journal output was truncated")
    output = result.get("out-data", "")
    if not isinstance(output, str):
        raise HostClientError("Invalid QEMU guest journal response")
    return output

def _valid_guest_logs(args):
    vmid = args.get("vmid")
    return (args.get("kind") in ("lxc", "qemu") and type(vmid) is int and 100 <= vmid <= 999999999
            and _valid_host_logs({key: value for key, value in args.items() if key not in {"kind", "vmid"}}))

def _valid_guest_exec(args):
    argv = args.get("argv")
    return (set(args) == {"target", "kind", "vmid", "argv"}
            and _valid_guest_logs({k: v for k, v in args.items() if k != "argv"})
            and isinstance(argv, list) and bool(argv)
            and all(isinstance(part, str) and "\0" not in part for part in argv)
            and bool(argv[0]))

def _shell_exec_result(raw, context):
    output = raw.decode("utf-8", errors="replace")
    end = re.search(r"\n__COMMANDER_GUEST_EXIT__=(\d{1,3})\n\Z", output)
    if end is None or int(end[1]) > 255:
        raise HostClientError(f"{context} command completion not confirmed; inspect before retrying")
    return {"exit_code": int(end[1]), "output": output[:end.start()], "output_merged": True}

def _qemu_exec_result(raw):
    try:
        result = json.loads(raw)
    except (ValueError, RecursionError):
        raise HostClientError("Invalid QEMU guest command response") from None
    if not isinstance(result, dict) or not _binary_flag(result.get("exited"), 1):
        raise HostClientError("QEMU guest command completion not confirmed; inspect before retrying")
    if any(not _binary_flag(result.get(key, 0), 0) for key in ("out-truncated", "err-truncated")):
        raise HostClientError("QEMU guest command output was truncated; inspect before retrying")
    code, signal = result.get("exitcode"), result.get("signal")
    if not ((type(code) is int and signal is None) or (code is None and type(signal) is int)):
        raise HostClientError("Invalid QEMU guest command exit status")
    stdout, stderr = result.get("out-data", ""), result.get("err-data", "")
    if not isinstance(stdout, str) or not isinstance(stderr, str):
        raise HostClientError("Invalid QEMU guest command output")
    return {"exit_code": code, "signal": signal, "stdout": stdout, "stderr": stderr}

_NATIVE_EXEC_MAX_TIMEOUT = 35

_NATIVE_EXEC_MAX_FRAME = 60000

_NATIVE_EXEC_OUTPUT_LIMIT = 16 * 1024

def _valid_exec_arguments(args, *, shell_allowed=True):
    """Validate transport fields, never command names or command content."""
    allowed = {"argv", "cwd", "env", "timeout_seconds"} | ({"shell"} if shell_allowed else set())
    if not isinstance(args, dict) or set(args) - allowed:
        return False
    if ("argv" in args) == ("shell" in args):
        return False
    if "argv" in args:
        argv = args["argv"]
        if (not isinstance(argv, list) or not argv or not argv[0]
                or any(not isinstance(part, str) or "\0" in part for part in argv)):
            return False
    elif not isinstance(args["shell"], str) or "\0" in args["shell"]:
        return False
    if "cwd" in args and (not isinstance(args["cwd"], str) or not args["cwd"] or "\0" in args["cwd"]):
        return False
    if "env" in args:
        env = args["env"]
        if (not isinstance(env, dict) or any(
                not isinstance(key, str) or not key or "=" in key or "\0" in key
                or not isinstance(value, str) or "\0" in value for key, value in env.items())):
            return False
    timeout = args.get("timeout_seconds", 30)
    return type(timeout) is int and 1 <= timeout <= _NATIVE_EXEC_MAX_TIMEOUT

def _valid_host_exec(args):
    return (isinstance(args, dict) and isinstance(args.get("target"), str)
            and _ALIAS.fullmatch(args["target"]) is not None
            and _valid_exec_arguments({key: value for key, value in args.items() if key != "target"}))

def _is_native_exec(request):
    return (isinstance(request, dict) and request.get("operation") == "host_exec"
            and _valid_exec_arguments({key: value for key, value in request.items() if key != "operation"},
                                      shell_allowed=False)
            and len(json.dumps(request).encode("utf-8")) <= _NATIVE_EXEC_MAX_FRAME)

def _native_exec_result(report):
    import base64
    import binascii
    fields = {"status", "exit_code", "signal", "stdout_base64", "stderr_base64",
              "stdout_truncated", "stderr_truncated", "failure"}
    try:
        if not isinstance(report, dict) or set(report) != fields:
            raise ValueError
        status, code, signal, reason = (report[key] for key in ("status", "exit_code", "signal", "failure"))
        if not (code is None or (type(code) is int and 0 <= code <= 255)):
            raise ValueError
        if not (signal is None or (type(signal) is int and 1 <= signal <= 255)):
            raise ValueError
        if status == "exited":
            if reason is not None or (code is None) == (signal is None):
                raise ValueError
        elif status == "timed_out":
            if code is not None or reason != "execution_timeout":
                raise ValueError
        elif status == "unconfirmed":
            if code is not None or reason != "execution_interrupted":
                raise ValueError
        elif status == "start_failed":
            if code is not None or signal is not None or reason not in ("not_found", "permission_denied", "could_not_start"):
                raise ValueError
        else:
            raise ValueError
        result = {key: report[key] for key in ("status", "exit_code", "signal", "failure")}
        for stream in ("stdout", "stderr"):
            encoded = report[stream + "_base64"]
            truncated = report[stream + "_truncated"]
            if not isinstance(encoded, str) or type(truncated) is not bool:
                raise ValueError
            raw = base64.b64decode(encoded, validate=True)
            if (len(raw) > _NATIVE_EXEC_OUTPUT_LIMIT or base64.b64encode(raw).decode("ascii") != encoded
                    or (truncated and len(raw) != _NATIVE_EXEC_OUTPUT_LIMIT)):
                raise ValueError
            result[stream] = raw.decode("utf-8", errors="replace")
            result[stream + "_truncated"] = truncated
        return result
    except (ValueError, TypeError, binascii.Error, UnicodeError):
        raise HostClientError("Native command outcome not confirmed; inspect before retrying") from None

def _is_docker_request(request):
    if not isinstance(request, dict) or set(request) != {"operation", "method", "path", "data"}:
        return False
    if request["operation"] != "docker_local" or not isinstance(request["path"], str):
        return False
    path, method, data = request["path"], request["method"], request["data"]
    name = r"[A-Za-z0-9_.-]+"
    full_id = r"[a-f0-9]{64}"
    patterns = {
        "GET": rf"/(?:networks|volumes|networks/{name}|volumes/{name}|containers/{name}/json|containers/json\?all=1&filters=%7B%22volume%22%3A\+%5B%22{name}%22%5D%7D)",
        "POST": rf"/(?:containers/create\?name={name}|containers/{full_id}/rename\?name={name}|containers/{full_id}/(?:start|stop|restart|pause|unpause)|networks/create|volumes/create|networks/{full_id}/(?:connect|disconnect))",
        "DELETE": rf"/(?:containers/{full_id}\?force=false&v=false|networks/{full_id}|volumes/{name}\?force=false)",
    }
    if method not in patterns or not re.fullmatch(patterns[method], path):
        return False
    if method in ("GET", "DELETE") and data is not None:
        return False
    return len(json.dumps(request, ensure_ascii=True).encode()) <= 60000

def _is_file_transfer(request):
    import base64
    import binascii

    if not isinstance(request, dict) or request.get("operation") not in ("file_read", "file_write", "file_effect", "file_create_guarded", "file_change_guarded"):
        return False
    write = request["operation"] in ("file_write", "file_create_guarded", "file_change_guarded")
    if set(request) != ({"operation", "path", "content_base64"} if write else {"operation", "path"}):
        return False
    path = request["path"]
    if not isinstance(path, str) or not path.startswith("/") or "\x00" in path:
        return False
    # Reserve envelope metadata within the existing 64 KiB transport frame.
    if len(json.dumps(request, ensure_ascii=True)) > 65536 - 256:
        return False
    if not write:
        return True
    content = request["content_base64"]
    if not isinstance(content, str):
        return False
    try:
        return base64.b64encode(base64.b64decode(content, validate=True)).decode("ascii") == content
    except (ValueError, binascii.Error):
        return False

def _candidate_page(snapshot, offset):
    if type(offset) is not int or offset < 0:
        raise ValueError("Invalid candidate offset")
    report = snapshot.get("report")
    if not isinstance(report, dict):
        return snapshot
    rows = report["packages"]
    # Bound both row count and serialized response size.
    end = min(offset + 100, len(rows))
    while end > offset and len(json.dumps(rows[offset:end], ensure_ascii=True)) > 40000:
        end -= 1
    if end == offset and offset < len(rows):
        raise ValueError("Candidate exceeds page size")
    from .tune_candidates import category_counts
    return {**snapshot, "report": {**report, "packages": rows[offset:end],
            **({"category_counts": category_counts(rows)} if not report["truncated"] else {}),
            "total": None if report["truncated"] else len(rows), "offset": offset,
            "next_offset": end if end < len(rows) else None}}

def _is_package_job(request):
    if not isinstance(request, dict):
        return False
    operation = request.get("operation")
    job = request.get("job_id")
    if not isinstance(job, str) or re.fullmatch(r"[a-f0-9]{32}", job) is None:
        return False
    if operation == "package_job_status":
        return (set(request) <= {"operation", "job_id", "offset"}
                and ("offset" not in request or (type(request["offset"]) is int and request["offset"] >= 0)))
    if operation != "package_job" or set(request) != {"operation", "job_id", "action", "all", "packages"}:
        return False
    names, all_packages = request["packages"], request["all"]
    if (type(all_packages) is not bool or not isinstance(names, list)
            or any(not isinstance(n, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.:-]{0,159}", n) is None
                   for n in names) or len(set(names)) != len(names)):
        return False
    if request["action"] == "refresh":
        return not all_packages and not names
    return request["action"] == "apply" and all_packages != bool(names)

def _package_job_args(args, status=False):
    if not isinstance(args, dict) or not isinstance(args.get("target"), str) or not _ALIAS.fullmatch(args["target"].removeprefix("ssh:")):
        return False
    if status and "offset" in args:
        if type(args["offset"]) is not int or args["offset"] < 0:
            return False
        args = {k: v for k, v in args.items() if k != "offset"}
    fields = {"target", "job_id"} if status else {"target", "job_id", "action", "all", "packages"}
    if set(args) != fields:
        return False
    return _is_package_job({"operation": "package_job_status" if status else "package_job",
                            **{k: v for k, v in args.items() if k != "target"}})

_MANAGED_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")

def _is_service_status(request):
    return (isinstance(request, dict) and set(request) == {"operation", "unit"}
            and request["operation"] == "service_status" and isinstance(request["unit"], str)
            and _UNIT.fullmatch(request["unit"]) is not None)

def _agent_operation(request):
    from .agent_update import _VERSION, matches

    if (isinstance(request, dict) and request.get("operation") == "package_check" and set(request) in ({"operation", "offset"}, {"operation", "offset", "revision"}) and type(request.get("offset")) is int and request["offset"] >= 0 and ("revision" not in request or (isinstance(request["revision"], str) and re.fullmatch(r"[a-f0-9]{64}", request["revision"])))):
        return
    if request in ({"operation": "health"}, {"operation": "host_profile"}, {"operation": "package_check"}, {"operation": "package_worker"}) or _is_service_status(request) or agent_observation.is_start(request) or _is_file_transfer(request) or _is_package_job(request) or _is_native_exec(request) or _is_docker_request(request):
        return
    if isinstance(request, dict) and request.get("operation") in ("update", "update_confirm"):
        keys = {"operation", "version", "sha256"}
        if request["operation"] == "update":
            keys.update(("artifact_url", "inventory"))
            if "job_id" in request:
                if not isinstance(request["job_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", request["job_id"]):
                    raise HostClientError("Invalid update receipt job reference")
                keys.add("job_id")
        if (set(request) == keys and matches(_VERSION, request["version"])
                and isinstance(request["sha256"], str)
                and re.fullmatch(r"[a-f0-9]{64}", request["sha256"])
                and ("artifact_url" not in request or (
                    isinstance(request["artifact_url"], str) and len(request["artifact_url"]) <= 4096
                    and request["artifact_url"].startswith("https://")))):
            if "inventory" not in request:
                return
            inventory = request["inventory"]
            if (isinstance(inventory, dict)
                    and set(inventory) == {"schema_version", "version", "platform", "files"}
                    and type(inventory["schema_version"]) is int and inventory["schema_version"] == 1
                    and inventory["version"] == request["version"]
                    and inventory["platform"] in ("linux-amd64", "linux-arm64")
                    and inventory["files"] == [{"path": AGENT_RUNTIME_NAME, "sha256": request["sha256"]}]):
                return
    if (isinstance(request, dict) and set(request)=={"operation","job_id"}
            and request["operation"] in ("uninstall", "update_receipt") and isinstance(request["job_id"],str)
            and re.fullmatch(r"[a-f0-9]{32}",request["job_id"])):
        return
    raise HostClientError("Operation not implemented by the outbound host agent")
