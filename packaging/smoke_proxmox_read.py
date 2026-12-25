"""Read-only acceptance probe for an installed Commander and configured Proxmox."""
import argparse
import json
import subprocess


def smoke(argv, node, kind, vmid, timeout=30):
    # Keep the older CLI spelling, but use Commander's public kind in MCP.
    kind = "container" if kind == "lxc" else kind
    target = {"node": node, "kind": kind, "vmid": vmid}
    frames = [
        {"id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "commander-proxmox-smoke", "version": "1"}}},
        {"method": "notifications/initialized"},
    ]
    for request_id, name in enumerate(("proxmox_guest_status", "proxmox_guest_usage"), 2):
        frames.append({"id": request_id, "method": "tools/call",
                       "params": {"name": "operation_query", "arguments": {
                           "operation": "proxmox." + name, "parameters": target}}})
    payload = "".join(json.dumps({"jsonrpc": "2.0", **frame}) + "\n" for frame in frames)
    try:
        proc = subprocess.run(argv, input=payload, text=True, capture_output=True, timeout=timeout, check=False)
        if proc.returncode:
            return False
        replies = {}
        for line in proc.stdout.splitlines():
            reply = json.loads(line)
            if "id" not in reply:
                continue
            if type(reply["id"]) is not int or reply["id"] in replies:
                return False
            replies[reply["id"]] = reply["result"]
        if set(replies) != {1, 2, 3} or not replies[1].get("protocolVersion"):
            return False
        data = []
        for request_id in (2, 3):
            result = replies[request_id]
            if result.get("isError") is True or len(result["content"]) != 1:
                return False
            item = result["content"][0]
            if item["type"] != "text":
                return False
            data.append(json.loads(item["text"]))
        status, usage = data
        return all(isinstance(item, dict) and type(item.get("vmid")) is int
                   and all(item.get(key) == value for key, value in target.items())
                   and item.get("status") in {"running", "stopped", "paused"} for item in (status, usage))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", required=True)
    parser.add_argument("--kind", choices=("container", "lxc", "vm"), required=True)
    parser.add_argument("--vmid", required=True, type=int)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    argv = args.command[1:] if args.command[:1] == ["--"] else args.command
    passed = smoke(argv or ["homelab-commander-mcp"], args.node, args.kind, args.vmid)
    # No addresses, raw provider output or access credentials in test logs.
    print("Proxmox read smoke: " + ("PASS" if passed else "FAIL"))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
