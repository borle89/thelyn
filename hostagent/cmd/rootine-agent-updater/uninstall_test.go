package main

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestRemoveUninstallOwnedUsesFixedResources(t *testing.T) {
	root := t.TempDir()
	app, units, state := filepath.Join(root, "app"), filepath.Join(root, "units"), filepath.Join(root, "state")
	for _, d := range []string{app, units, state} {
		if err := os.Mkdir(d, 0700); err != nil {
			t.Fatal(err)
		}
	}
	for _, u := range uninstallUnits {
		if err := os.WriteFile(filepath.Join(units, u), []byte("unit"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	for n := range uninstallAppNames {
		if err := os.WriteFile(filepath.Join(app, n), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	protected := filepath.Join(root, "shared")
	if err := os.WriteFile(protected, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(protected, filepath.Join(state, "link")); err != nil {
		t.Fatal(err)
	}
	var calls []string
	run := func(_ context.Context, c string, a ...string) error {
		calls = append(calls, c+" "+strings.Join(a, " "))
		return nil
	}
	if err := removeUninstallOwned(context.Background(), app, units, state, "fixture", run); err != nil {
		t.Fatal(err)
	}
	for _, d := range []string{app, state} {
		if _, err := os.Stat(d); !os.IsNotExist(err) {
			t.Fatalf("left %s", d)
		}
	}
	if data, err := os.ReadFile(protected); err != nil || string(data) != "keep" {
		t.Fatal("unrelated resource changed")
	}
	if len(calls) != 5 || !strings.Contains(calls[0], "disable --now homelab-commander-agent-update.path") || !strings.Contains(calls[4], "userdel -- fixture") {
		t.Fatal(calls)
	}
}

func TestRemovePackageWorkerOwnedUnits(t *testing.T) {
	root := t.TempDir()
	app, units, state := filepath.Join(root, "app"), filepath.Join(root, "units"), filepath.Join(root, "state")
	for _, d := range []string{app, units, state} {
		if err := os.Mkdir(d, 0700); err != nil {
			t.Fatal(err)
		}
	}
	for _, u := range append(append([]string{}, uninstallUnits...), packageUnits...) {
		if err := os.WriteFile(filepath.Join(units, u), []byte("unit"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	var calls []string
	run := func(_ context.Context, c string, a ...string) error {
		calls = append(calls, c+" "+strings.Join(a, " "))
		return nil
	}
	if err := removeUninstallOwned(context.Background(), app, units, state, "", run); err != nil {
		t.Fatal(err)
	}
	for _, u := range append(append([]string{}, uninstallUnits...), packageUnits...) {
		if _, err := os.Stat(filepath.Join(units, u)); !os.IsNotExist(err) {
			t.Fatal(u, err)
		}
	}
	if !strings.Contains(strings.Join(calls, "\n"), "disable --now homelab-commander-agent-packages.path") || !strings.Contains(strings.Join(calls, "\n"), "stop homelab-commander-agent-packages.service") {
		t.Fatal(calls)
	}
}
