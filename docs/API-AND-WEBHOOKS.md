# Configured APIs and webhooks

Thelyn uses the same `api_catalog`, `api_read` and `api_write` tools for
configured REST services and Gitea. A provider and resource name select the
destination and method from local configuration; an MCP request does not
supply a remote URL. No service is enabled until configured.

## Generic REST endpoints

Set `HOMELAB_COMMANDER_REST_CONFIG` to a JSON file mounted in Thelyn:

```json
{
  "inventory": {
    "url": "https://service.example.invalid/api",
    "credential_ref": "inventory-service",
    "auth": "Bearer",
    "resources": {
      "items": {"method": "GET", "path": "/objects", "query": ["q"]},
      "one": {"method": "GET", "path": "/objects/{id}"},
      "create": {"method": "POST", "path": "/objects", "body": true}
    }
  }
}
```

Omit `credential_ref` for an unauthenticated service. Existing configured file
or Vault credential references work unchanged. Supply only the configured query
names and an optional JSON object for a resource with `body` enabled.
For a path such as `/objects/{id}`, pass `{"path":{"id":"123"}}`. Only the
configured placeholders are accepted, each as a single URL path segment. Keep
service credentials on trusted connections, for example HTTPS with its CA
mounted in Thelyn. REST does not follow redirects or automatically retry
writes whose outcome was not confirmed.

## Multipart REST requests

For endpoints that accept file uploads, configure a named operation with a
`multipart` specification instead of `body: true`. The latter continues
to send a JSON body. Multipart is available for REST write methods.

Example: add this operation to the existing `resources` of a PDF library
provider (keep its current URL, credential reference and authentication):

```json
{
  "upload": {
    "method": "POST",
    "path": "/api/v1/storage/files",
    "multipart": {
      "files": ["file"],
      "optional_files": ["historyBundle", "auditLog"]
    }
  }
}
```

This is the file field expected by the Stirling PDF storage endpoint.
Configure the provider's API key as usual; authorization at the upstream
service decides which account or workspace receives the file. Thelyn does
not choose a different account or bypass service permissions.

`files` names required file parts. `optional_files` and `fields` optionally
name additional file parts and text form fields. All names must be distinct.
Use `operation_discover` for the configured resource's exact schema, then
call `operation_execute`. For example, with a provider named
`pdf-library` and the resource above:

```json
{
  "operation": "pdf-library.upload",
  "parameters": {
    "multipart": {
      "files": {
        "file": {
          "filename": "example.pdf",
          "content_type": "application/pdf",
          "content_base64": "JVBERi0xLjQK"
        }
      }
    }
  }
}
```

The example shows the JSON shape, not a complete PDF. Encode the actual file
bytes as standard base64 in the caller; `filename` is the basename to send
and `content_type` defaults to `application/octet-stream`. For configured
text fields, add an optional `"fields":{"title":"Example"}` alongside
`files`. Path and query parameters remain separate and configured as before.
The adapter constructs the multipart content type and boundary itself. It
does not read local paths or fetch caller-supplied URLs.

The existing 1 MiB REST body and MCP message bounds still apply, including
multipart framing or base64 and JSON-RPC overhead respectively; the usable
binary payload is therefore smaller than 1 MiB. Other clients or proxies
may have their own message-size limits. This is a bounded one-request upload,
not a streaming or resumable upload protocol. The existing JSON response
contract, configured authentication, generic external API write policy,
approval handling and audit behavior are unchanged. A missing or malformed
required part is rejected before delivery. As with other REST writes, an
unconfirmed outcome must be checked upstream before retrying.


## Outgoing webhooks

See [Outgoing platform webhook catalogue](OUTGOING-WEBHOOKS.md) for automatic events, delivery configuration, retry history and the explicit test operation. The following legacy manual sender remains separate.

Set `HOMELAB_COMMANDER_WEBHOOK_OUTPUT_CONFIG` to a protected JSON file:

```json
{
  "destinations": {
    "notifications": {
      "url": "https://receiver.example.invalid/events",
      "credential_ref": "notification-hook"
    }
  }
}
```

Call `operation_query` with operation `webhook-out.destinations` to see
configured names. Call `operation_execute` with operation `webhook-out.send`
and parameters `{"destination":"notifications","payload":{"event":"sample"}}`
to send a single JSON POST. A credential ref is optional. The result gives
the HTTP status, not the receiver's raw body. On unconfirmed delivery, check
the receiver before repeating the request. This does not turn on any
previously configured or production webhooks.
