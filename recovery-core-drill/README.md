# Recovery drill: Thelyn Core and offline state

The runner builds the shipped Thelyn Core and separate Recovery images from the source under test. It uses
the published Compose recipe with a test-only no-network overlay. It drives
the installed MCP stdio command as a local operator without changing access
behavior. A blank control has no Proxmox operation; the old Core and a fresh,
independent Compose project both expose it after loading the fixture target.
The old Compose project is stopped before the backup operation; the new
project uses restored configuration. The target is a reserved invalid name
and is not contacted. There are no live volumes, credentials, or published
ports. Only ephemeral CI runner resources are used.

This proves the real Core image/entrypoint can consume one restored setting
through normal MCP stdio, not Web/Pocket ID, HTTPS MCP, agents, real databases,
a complete Core state volume, or production disaster recovery. The synthetic
database recovery drill is separate.

## Exact-image, protected state and SQLite extension

The exact candidate drill additionally runs `run_full.sh` after the original
packaged Core drill. The CI builds the reviewed source with its revision label,
records the immutable local OCI image ID, and runs both original and replacement
containers by that same image ID (no tag re-resolution or pull). Its synthetic
application state includes the actual WebBootstrap SQLite operator database
with committed WAL data, an ordinary protected configuration directory,
credential mapping, and synthetic Proxmox token. An authenticated loopback
fixture endpoint requires that restored credential; the actual installed MCP
stdio query must return its fixture inventory. The actual installed Web UI
entrypoint must accept the restored fixture operator credential and reject a
wrong credential or missing authentication. This uses the existing local
operator test contract only; real Pocket ID sign-in/session and any real
credentials are not involved.

The original Core exits before the independent Recovery container receives and
verifies the encrypted snapshot. The sender receives only the public
certificate; the private key stays in the independent fixture volume. The
replacement never mounts the original source or keypair. Native SQLite backup
captures the committed database state without copying WAL sidecars. Ordinary
file and directory mode bits are retained, and the fixture uses the same
non-root UID as the packaged application (10001). Recovery does not currently
restore arbitrary original user/group ownership, ACLs or multiple stores as one
transaction; do not treat this synthetic case as a complete production export.

**Integrity boundary:** this verifies an immutable locally built image ID and its exact source revision. It does not verify an official artifact signature or perform a production restore. No real key, account, endpoint, image release, deployment or restore is used by this test.
