"""One real stdio Server session, with only Proxmox provider I/O mocked."""
from io import StringIO
import json
import unittest
from unittest.mock import patch
from urllib.parse import quote

from homelab_commander import proxmox_admin, proxmox_guest_restore
from homelab_commander.server import Server
from homelab_commander.tools import Tool

DEST = {"node": "lab", "kind": "vm", "vmid": 102}
SOURCE = "backup-store:backup/vzdump-qemu-101-2026_12_15-10_00_00.vma.zst"
TASK = "UPID:lab:000AA:000BC:000DD:qmrestore:102:operator@pve!api:"
SHAPE = {"type": "object"}


class ProxmoxRestoreStdio(unittest.TestCase):
    def test_submit_poll_and_independent_destination_readback(self):
        restore, status, inspect = "proxmox_guest_restore", "proxmox_restore_status", "proxmox_guest_status"
        registry = {
            restore: Tool(restore, "Restore guest", SHAPE, proxmox_guest_restore.guest_restore,
                          read_only=False, validate_arguments=proxmox_guest_restore.restore_arguments),
            status: Tool(status, "Restore status", SHAPE, proxmox_guest_restore.guest_restore_status,
                         validate_arguments=proxmox_guest_restore.restore_status_arguments),
            inspect: Tool(inspect, "Guest status", SHAPE, proxmox_admin.guest_status,
                          validate_arguments=proxmox_admin.guest_arguments),
        }
        def call(idx, name, args):
            route = "operation_query" if name == inspect else "operation_job"
            return {"id": idx, "method": "tools/call", "params": {"name": route, "arguments": {
                "operation": f"proxmox.{name}", "parameters": args}}}
        events = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                        "clientInfo": {"name": "fixture", "version": "1"}}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            call(3, restore, DEST | {"storage": "lab-disk", "volume": SOURCE}),
            call(4, status, DEST | {"task": TASK}),
            call(5, status, DEST | {"task": TASK}),
            call(6, inspect, DEST),
            call(7, status, DEST | {"task": TASK.replace(":102:", ":103:")}),
            call(8, status, DEST | {"task": TASK}),  # Provider now reports wrong destination.
            {"id": 9, "method": "tools/call", "params": {"name": "operation_discover", "arguments": {}}},
        ]
        output, audit = StringIO(), StringIO()
        server = Server(None, "local-operator", registry=registry, audit=audit,
                        local_tools=frozenset(registry), local_writes=frozenset({restore}))
        payload = StringIO("".join(json.dumps({"jsonrpc": "2.0", **event}) + "\n" for event in events))
        current = {"vmid": 102, "status": "stopped", "private_value": "fixture-sensitive"}
        with patch.object(proxmox_guest_restore, "_api", side_effect=[
            [{"volid": SOURCE}], [{"storage": "lab-disk", "active": 1}], 102, TASK,
            {"upid": TASK, "status": "running"}, {"upid": TASK, "status": "stopped", "exitstatus": "OK"}, current,
            {"upid": TASK, "status": "stopped", "exitstatus": "OK"}, {"vmid": 103, "status": "stopped"},
        ]) as wire, patch.object(proxmox_admin, "_api", return_value=current) as independent:
            server.serve(payload, output)
        replies = {row["id"]: row["result"] for row in map(json.loads, output.getvalue().splitlines())}
        schema = {entry["name"]: entry["annotations"]["readOnlyHint"] for entry in replies[2]["tools"]}
        self.assertEqual(schema, {"operation_discover": True, "operation_query": True, "operation_execute": False,
                                  "operation_job": False, "operation_transfer": False, "operation_configure": False})
        discovered = json.loads(replies[9]["content"][0]["text"])["operations"]
        self.assertEqual({entry["id"]: (entry["tool"], entry["read_only"]) for entry in discovered}, {
            f"proxmox.{restore}": ("operation_job", False),
            f"proxmox.{status}": ("operation_job", True),
            f"proxmox.{inspect}": ("operation_query", True),
        })
        def value(idx):
            self.assertIs(replies[idx]["isError"], False)
            return json.loads(replies[idx]["content"][0]["text"])
        self.assertEqual(value(3)["state"], "submitted")
        self.assertEqual(value(3)["task"], TASK)
        self.assertEqual(value(4)["state"], "running")
        self.assertEqual(value(5), DEST | {"state": "restored", "guest_status": "stopped"})
        self.assertEqual(value(6), DEST | {"status": "stopped"})
        self.assertIs(replies[7]["isError"], True)
        self.assertIs(replies[8]["isError"], True)
        self.assertNotIn("fixture-sensitive", output.getvalue() + audit.getvalue())
        task_path = "/nodes/lab/tasks/" + quote(TASK, safe="") + "/status"
        current_path = "/nodes/lab/qemu/102/status/current"
        self.assertEqual([entry.args[0] for entry in wire.call_args_list], [
            "/nodes/lab/storage/backup-store/content?content=backup", "/nodes/lab/storage?content=images",
            "/cluster/nextid?vmid=102", "/nodes/lab/qemu", task_path,
            task_path, current_path, task_path, current_path,
        ])
        self.assertEqual(wire.call_args_list[3].kwargs,
                         {"submit": True, "form": {"archive": SOURCE, "force": "0", "start": "0",
                                                   "storage": "lab-disk", "vmid": "102"}})
        independent.assert_called_once_with(current_path)
