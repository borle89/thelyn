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
