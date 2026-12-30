package main

import (
	"encoding/json"
	"os"
	"testing"
)

func TestEndpointUsesConfiguredScheme(t *testing.T) {
	for input, want := range map[string]string{
		"https://thelyn.example:8443/": "wss://thelyn.example:8443/agent/connect",
		"http://192.0.2.1:8080":        "ws://192.0.2.1:8080/agent/connect",
	} {
		got, err := origin(input)
		if err != nil || endpoint(got, "/agent/connect") != want {
			t.Fatalf("origin %q: %v, %v", input, got, err)
		}
	}
	for _, invalid := range []string{"ftp://thelyn.example", "https://u@thelyn.example", "http://thelyn.example/api", "https://thelyn.example#x"} {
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

// Installed systemd drop-ins using the original environment contract still work.
func TestSystemUpdaterBrandingCompatibility(t *testing.T) {
	t.Setenv("ROOTINE_AGENT_SYSTEM_UPDATER", "1")
	t.Setenv("THELYN_AGENT_SYSTEM_UPDATER", "0")
	if systemUpdaterDefault() {
		t.Fatal("explicit Thelyn setting should take precedence")
	}
	t.Setenv("THELYN_AGENT_SYSTEM_UPDATER", "1")
	if !systemUpdaterDefault() {
		t.Fatal("Thelyn setting ignored")
	}
	if err := os.Unsetenv("THELYN_AGENT_SYSTEM_UPDATER"); err != nil {
		t.Fatal(err)
	}
	if !systemUpdaterDefault() {
		t.Fatal("installed legacy drop-in ignored")
	}
}
