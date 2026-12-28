# Named Thelyn targets

Configure zero, one or several named targets for the same service. There is no
fixed target-count limit. Configure aliases, addresses and credential references
outside the image. An alias identifies a connection, not a Proxmox node, Docker
container or Gitea repository. New targets reuse existing tools. An empty
named configuration disables that module; it does not fall back to another
configured host. A configured but offline target remains visible and reports
connection failure on use.

For existing installations, the individual Proxmox configuration file, Docker
socket and Gitea URL/credential settings still work when the corresponding
named settings are not selected. Multiple targets require an explicit name in
calls to that module. A single target may be used without specifying a name.

| Variable | JSON object values |
| --- | --- |
| `HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG` | `{"url":"https://pve.example.invalid:8006","credential_ref":"example-pve"}` |
| `HOMELAB_COMMANDER_DOCKER_TARGETS_CONFIG` | `{"socket":"/run/docker-lab.sock"}` or `{"url":"https://engine.example.invalid:2376","ca_file":"/config/engine-ca.pem"}` |
| `HOMELAB_COMMANDER_GITEA_TARGETS_CONFIG` | `{"url":"https://git.example.invalid","credential_ref":"example-git"}` |

For each config file, use an object keyed by target name. For example:

```json
{
  "first": {"url":"https://pve-a.example.invalid:8006","credential_ref":"pve-a"},
  "second": {"url":"https://pve-b.example.invalid:8006","credential_ref":"pve-b"}
}
```

With the base Compose file, set the corresponding `COMMANDER_PROXMOX_TARGETS_CONFIG`,
`COMMANDER_DOCKER_TARGETS_CONFIG` or `COMMANDER_GITEA_TARGETS_CONFIG` to an
in-container path under the mounted config directory. Set file permissions and
mounts as in the existing deployment documentation; keep real tokens outside
target files and source. Ensure Thelyn can reach each endpoint and verify
its certificate. Gitea and Proxmox can also use an explicitly configured HTTP
origin on a trusted LAN. That sends credentials without TLS and does not change
the public MCP listener, SSH host agents or Docker transport. Optional Docker HTTPS options are `ca_file` and the paired
`client_cert_file` / `client_key_file`. Unix endpoints must be mounted at their
configured paths. A Docker target can also set `compose_project` and optionally
the corresponding `compose_rendered` path. Gitea Git operations use a target's
optional `git_checkouts` map (repository to local checkout); they do not reuse
another Gitea target's checkout.

Use `target` on a Docker or Proxmox tool and in `parameters` for a Gitea
`api_read` or `api_write` resource. The catalog describes which targets are
allowed by configuration. Named REST providers, webhook destinations/routes
and host-agent endpoints continue to use their existing names and configuration.

A remote Compose mapping can use a separately configured host route:

```json
{"lab-compose":{"host":"ssh:lab","remote_socket":"/run/docker.sock","compose_project":"lab","compose_file":"/srv/lab/compose.yaml"},"agent-compose":{"host":"agent:agent.lab","remote_socket":"/var/run/docker.sock","compose_project":"app","compose_file":"/srv/app/compose.yaml"}}
```

`ssh:` selects managed SSH and `agent:` selects an outbound Agent alias, even
when their aliases collide. The host must already be configured through the
existing host configuration. These mappings support Compose service discovery
and stack status, as well as Compose apply, service update and lifecycle operations through the existing policy and selected host route. Remote command output is subject to the existing host transport limits.
