# SOAP and WebSocket API targets

The API target editor supports REST (default), SOAP 1.1 and JSON WebSocket
connections. Existing REST targets and dedicated FRITZ!Box TR-064 targets keep
their existing configuration. The common API target registry uses the same
operator-managed profile and credential references for these protocols.

Open **API → New target**, choose the connection type first, and then set the endpoint, authentication and
named operations. In the creation form, **Replace operations with selected sample** fills
the operations field for the selected protocol; adapt the sample to your service.
Changing protocol leaves the field untouched; only the explicit sample button
replaces the operations. Without JavaScript, the examples remain
available for manual entry. SOAP uses the full HTTP(S) endpoint; WebSocket uses the full
WS(S) endpoint. Named operations with `"mode":"read"` are exposed through
`operation_query`; operations without mode or with `"mode":"write"` use
`operation_execute` and the existing central policy. Mark an operation read-only
only if the upstream action is read-only. The target's schema and parameters are
visible through `operation_discover`.

## SOAP 1.1

Example operation JSON in the editor:

```json
{
  "status": {
    "mode": "read",
    "namespace": "urn:example",
    "operation": "GetStatus",
    "action": "urn:example#GetStatus",
    "parameters": ["name"]
  }
}
```

For a target named `example`, call `operation_query` with
`{"operation":"example.status","parameters":{"parameters":{"name":"fixture"}}}`.
XML names, namespace and SOAPAction are configured by the operator; parameters
are XML text elements. The response includes the HTTP status and normalized
XML. SOAP faults or unconfirmed requests return an error. This adapter does
not auto-generate WSDL operations or support SOAP 1.2-specific bindings.

## WebSocket

Example operations:

```json
{
  "states": {
    "mode": "read",
    "message": {"id":1,"type":"get_states"}
  }
}
```

The request message uses the operator-configured fields. Optional
`"parameters":["field"]` declares additional fields supplied by the caller.
Each exchange opens one socket, optionally sends one JSON object, receives
one response by default, then closes. Set `"response_count"` to a number from
1 to 10 for bounded multiple responses. Omit `message` for receive-only
connections. Text responses are returned as JSON when parseable, otherwise as
text. Indefinite subscriptions and binary frames are not supported.

For Home Assistant, use its `ws://HOST:8123/api/websocket` or
`wss://HOST/api/websocket` endpoint, select **Home Assistant (WebSocket)**
authentication, and enter a protected credential reference holding the access
token. The adapter handles the initial authentication challenge and uses the
token internally. Other targets can use existing bearer, token or API-key
headers, or no authentication. Directly configured operations can also use
existing custom request headers with protected references.

Use a no-argument read operation for the API target's connection test.
REST-only diagnosis inventory remains restricted to REST; SOAP and WebSocket
connection tests are performed via configured operations, not speculative
HTTP GET probes.

The shipped MCP images already contain the WebSocket runtime dependency. A
source installation needs the existing `agent-link` optional dependency group
to execute WebSocket operations.

