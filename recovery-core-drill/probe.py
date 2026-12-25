"""Check the real packaged MCP stdio entrypoint, and no external target."""
import argparse
import json
import subprocess

parser = argparse.ArgumentParser()
parser.add_argument("expected", choices=("present", "absent"))
parser.add_argument("command", nargs=argparse.REMAINDER)
args = parser.parse_args()
protocol = "2025-06-18"
records = [
    dict(id=1, method="initialize", params={"protocolVersion": protocol,
         "capabilities": {}, "clientInfo": {"name": "recovery-core-drill", "version": "1"}}),
    dict(method="notifications/initialized"),
    dict(id=2, method="tools/call", params={"name": "operation_discover",
         "arguments": {"module": "proxmox"}}),
]
wire = "".join(json.dumps(dict(jsonrpc="2.0", **record)) + "\n" for record in records)
run = subprocess.run(args.command, text=True, input=wire, capture_output=True, timeout=30)
if run.returncode:
    raise SystemExit(run.stderr)
replies = {record["id"]: record["result"] for record in map(json.loads, run.stdout.splitlines())}
assert replies[1]["protocolVersion"] == protocol, replies[1]
assert replies[1]["serverInfo"] == {"name": "homelab-commander", "version": "0.0.1"}, replies[1]
assert replies[2]["isError"] is False, replies[2]
items = json.loads(replies[2]["content"][0]["text"])["operations"]
present = any(item["id"] == "proxmox.proxmox_list_guests" for item in items)
assert present == (args.expected == "present"), items
print("Pinned Thelyn Core version and read-only MCP Proxmox catalog:", args.expected)
