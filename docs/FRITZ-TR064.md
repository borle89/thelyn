# FRITZ!Box via TR-064
     
Thelyn can read a configured FRITZ!Box's event log, Mesh topology and WLAN connection data. It can also discover and invoke the TR-064 actions that each configured box advertises. It does not expose a new MCP tool or change router settings during setup or discovery.

1. On each box, use an account with permission to access FRITZ!Box settings and enable access for applications on the LAN. Do not expose TR-064 to the internet.
2. Store each password using the existing Thelyn credential mapping. Do not put passwords in the target map.
3. Set `HOMELAB_COMMANDER_FRITZ_TARGETS_CONFIG` to an operator-owned JSON file with mode `0600`. The URLs below are examples; set the actual ports. Use HTTPS with a trusted certificate where available; HTTP Digest on port 49000 does not encrypt the event or topology response.

```json
{
  "mesh-master": {
    "url": "http://192.0.2.1:49000",
    "username": "commander",
    "credential_ref": "fritz-master"
  },
  "mesh-client": {
    "url": "http://192.0.2.2:49000",
    "username": "commander",
    "credential_ref": "fritz-client"
  }
}
```

Alternatively, open **API → New target** in the existing operator Web session and use **Add FRITZ!Box (TR-064)**. The form takes a reference to a provisioned credential, not the password. To enable the form, initialize the protected JSON file (an empty `{}` is accepted) and configure `HOMELAB_COMMANDER_FRITZ_TARGETS_CONFIG` in both Core and Web. For split deployments mount the same configuration directory into both, writable to the Web service's existing operator UID, so Core can see atomic replacements. A single-file bind mount is not sufficient. Saving does not contact the box; restart Core to load newly added targets, then verify authentication with a read-only TR-064 call.

Check the available actions with `operation_discover` and `{"module":"fritz"}`. Invoke them via `operation_query`, for example:

```json
{"operation":"fritz.events","parameters":{"target":"mesh-client","limit":50}}
```

`fritz.mesh` takes the target name. `fritz.wifi` also takes the radio/service index (1, 2 or 3). The returned radio fields depend on the FRITZ!OS version and device role. Check the Mesh topology to identify the relevant link; an absent field is not evidence that the link failed. A successful discovery only means the target is configured, not that authentication has succeeded.

## Device-specific actions

Use `operation_query` with `fritz.catalog` and the target name to list services. Pass the returned `service` ID to the same action to list its actions and their input/output types. This retrieves the description from the chosen router and does not run the actions.

Use the existing `operation_execute` with `fritz.call` and the target, service ID, action name, and named `arguments`. Thelyn validates the action and parameter names against that device's own description. TR-064 does not declare a reliable read/write classification, so the generic invocation is always behind `operation_execute`, even for reads; the three typed diagnostic reads remain separately available via `operation_query`. Router account permissions and firmware still determine success.

For a secret action input, put its parameter name and existing credential reference in `credential_refs` instead of sending the secret in `arguments`. Credential-like output fields and session links are masked. There is no automatic follow-up of file links in the generic response. The dedicated Mesh action fetches its own same-origin topology document.
