package main

import (
	"encoding/json"
	"testing"
)

func TestProfileFieldsDoNotExecuteShell(t *testing.T) {
	fields := profileFields("ID=debian\nVERSION_ID=\"13\"\nPRETTY_NAME='Debian 13'\n", "=")
	if fields["ID"] != "debian" || fields["VERSION_ID"] != "13" || fields["PRETTY_NAME"] != "Debian 13" {
		t.Fatalf("unexpected fields: %#v", fields)
	}
	if profileText("bad\x00value") != "" {
		t.Fatal("control character accepted")
	}
}

func TestHostProfileIsBoundedAndReadOnly(t *testing.T) {
	p := hostProfile()
	if p["schema_version"] != 1 || p["agent_version"] != agentVersion {
		t.Fatalf("identity fields not present")
	}
	for _, name := range []string{"os", "cpu", "memory", "disks", "network", "package_managers", "runtimes"} {
		group, ok := p[name].(map[string]any)
		if !ok || group["source"] == nil || group["status"] == nil {
			t.Fatalf("missing evidence in %s", name)
		}
	}
	body, err := json.Marshal(p)
	if err != nil || len(body) > 32768 {
		t.Fatalf("profile must fit bounded wire frame: %d bytes, %v", len(body), err)
	}
}
