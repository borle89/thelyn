# Proxmox and Docker: joint acceptance on disposable targets

Run this after CI is green on the exact candidate. A fixture test is not a
substitute for this run. Record the candidate commit and wheel SHA-256, Engine and
PVE versions, test resource names/IDs, and each observed result. Do not copy
credentials, raw backend responses, or private network addresses into the report.

## Before the live run: verify the wheel locally

```sh
sh packaging/verify_installed_wheel.sh dist/homelab_commander-0.0.1-py3-none-any.whl
```

This installs the wheel into a throwaway environment without fetching packages.
The three checks exercise the actual installed entry points with local stand-ins:
Proxmox over TLS, Docker over loopback HTTP, and package update/rollback using a
substitute for the Docker command. No lab credentials or real daemon are used.
These checks do not replace the live procedure below.

## Prepare

- Use a lab PVE node and dedicated non-production VM/LXC with no useful data.
  Record guest kind, node, VMID and expected initial state. Use an account/token
  scoped to the test guests and requested operations. Match the configuration
  and credentials-file format in the Thelyn setup docs; trust the lab CA
  instead of disabling TLS validation.
- Use a separate test Docker daemon/socket. A project name does not isolate a
  privileged Docker socket from containers in other projects. Prepare a
  disposable container and a project with an unprivileged service named
  `fixture-web`, using a preloaded/pinned test image. Keep unrelated test
  service and Compose one-off containers as controls. Record their immutable
  IDs. Docker Engine API 1.41+ gives the documented single-sample semantics.
- Install the candidate wheel into a throwaway venv. Start its
  `homelab-commander-mcp` stdio command from a neutral directory. Point
  `HOMELAB_COMMANDER_PROXMOX_CONFIG`,
  `HOMELAB_COMMANDER_CREDENTIALS_CONFIG`,
  `HOMELAB_COMMANDER_DOCKER_SOCKET` and
  `HOMELAB_COMMANDER_COMPOSE_PROJECT` at the lab resources. Do not set legacy
  identity, policy, or approval-socket options for this run.
- In one MCP session, initialize, send `notifications/initialized`, and list
  tools. Confirm that tools from both providers appear (and write tools are
  marked as such). Keep using this same session for all checks below.

## Exercise exact targets

1. **PVE:** Read `proxmox_guest_status` and `proxmox_guest_usage` for the
   recorded exact target. Start the initially stopped disposable guest with
   `proxmox_guest_power` and `action: "start"`. Record the returned task ID as
   **submitted**, then call `proxmox_task_status` on that node and task until
   it reports stopped/OK. Read guest status again and independently compare in
   the PVE UI. If the task fails or is ambiguous, record it; do not retry blind.
2. **PVE snapshot:** On a disposable target with snapshot-capable storage,
   list snapshots, create a unique test snapshot with
   `proxmox_create_snapshot`, check the returned task, then verify the exact
   name appears in `proxmox_list_snapshots`. Skip rollback unless the test plan
   specifically calls for it; it would discard later changes.
3. **Docker:** Find the exact disposable container in `docker_list_containers`
   and compare `docker_inspect_container` to the recorded ID. Start it with
   `docker_start_container`; check it is running and retained that ID. Take
   one sample with `docker_stats_container` while it runs; compare its ID to
   the inspect result. Missing counters are not measured zero. Stop the
   disposable container and verify the stopped state.
4. **Compose:** Read `compose_service_detail` for `fixture-web` and compare
   all replica IDs to the prepared inventory. Call `compose_restart_service`
   for that service; read detail again. All original IDs must still be
   present and running; check the controls independently and verify that
   their start timestamps are unchanged.
5. **Negatives:** Pass an invalid guest ID or invalid service name. Expect a tool
   error and unchanged lab state. Separately test a valid known target with
   a test PVE token that lacks the write permission; provider refusal must
   not appear as success. Do not use any production target for these tests.

## Close

Record both providers’ readbacks in the same MCP session and the independent
PVE/Docker observations. Mark anything skipped, denied or ambiguous as not
accepted, with its reason. Clean up only the recorded disposable objects via
their native admin tools, after checking their IDs. Keep credential files and
raw audit logs out of the acceptance report.
