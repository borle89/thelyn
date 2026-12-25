package main

import (
	"encoding/json"
	"testing"
)

func TestEndpointUsesConfiguredScheme(t *testing.T) {
	for input, want := range map[string]string{
		"https://rootine.example:8443/": "wss://rootine.example:8443/agent/connect",
		"http://192.0.2.1:8080":         "ws://192.0.2.1:8080/agent/connect",
	} {
		got, err := origin(input)
		if err != nil || endpoint(got, "/agent/connect") != want {
			t.Fatalf("origin %q: %v, %v", input, got, err)
		}
	}
	for _, invalid := range []string{"ftp://rootine.example", "https://u@rootine.example", "http://rootine.example/api", "https://rootine.example#x"} {
		if _, err := origin(invalid); err == nil {
			t.Fatalf("accepted %q", invalid)
		}
	}
}

func TestHealthAndUnsupportedOperation(t *testing.T) {
	reply, err := handle([]byte(`{"type":"request","id":"a","operation":"health","arguments":{}}`))
	if err != nil || reply["id"] != "a" || reply["result"].(map[string]any)["status"] != "ok" {
		t.Fatalf("health: %v, %v", reply, err)
	}
	reply, err = handle([]byte(`{"type":"request","id":"b","operation":"not-implemented","arguments":{}}`))
	if err != nil || reply["error"] == nil || reply["result"] != nil {
		t.Fatalf("unsupported: %v, %v", reply, err)
	}
	if _, err = handle([]byte(`{"type":"request","id":"c","operation":"health","arguments":{},"extra":true}`)); err == nil {
		t.Fatal("accepted malformed request")
	}
}

func TestHostProfileRecollectionIsReadOnlyAndBounded(t *testing.T) {
	reply, err := handle([]byte(`{"type":"request","id":"profile","operation":"host_profile","arguments":{}}`))
	if err != nil || reply["error"] != nil || reply["result"] == nil {
		t.Fatalf("profile request: %v", err)
	}
	raw, err := json.Marshal(reply["result"])
	if err != nil || len(raw) > 32768 {
		t.Fatal("profile is not bounded JSON")
	}
	var profile map[string]any
	if err := json.Unmarshal(raw, &profile); err != nil || profile["schema_version"] != float64(1) ||
		profile["platform"] == nil || profile["runtimes"] == nil {
		t.Fatal("profile result is not the existing typed evidence")
	}
	bad, err := handle([]byte(`{"type":"request","id":"profile","operation":"host_profile","arguments":{"command":"fixture"}}`))
	if err != nil || bad["error"] == nil || bad["result"] != nil {
		t.Fatal("profile accepted an extra argument")
	}
}
