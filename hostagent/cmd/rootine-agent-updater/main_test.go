package main

import "testing"

func TestRejectCallerSelectedRuntimeArguments(t *testing.T) {
	for _, args := range [][]string{
		{}, {"--user-systemd"}, {"--system-fixture"}, {"--system-worker", "--request", "/tmp/input"},
		{"--system-worker", "--agent-unit", "docker.service"},
		{"--system-recover", "--binary", "/tmp/custom"},
	} {
		if err := run(args); err == nil {
			t.Fatalf("unexpectedly accepted %v", args)
		}
	}
}
