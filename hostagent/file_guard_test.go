package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestGuardedFileEffects(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "file")
	args := map[string]json.RawMessage{"path": mustJSON(t, path), "content_base64": mustJSON(t, "bmV3")}
	if got := nativeFile("file_change_guarded", args); got["code"] != "target_changed" {
		t.Fatalf("change absent: %v", got)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatalf("change created a file: %v", err)
	}
	if got := nativeFile("file_create_guarded", args); got["status"] != "ok" {
		t.Fatalf("create: %v", got)
	}
	link := filepath.Join(dir, "link")
	if err := os.Link(path, link); err != nil {
		t.Fatal(err)
	}
	args["content_base64"] = mustJSON(t, "dXBkYXRlZA==")
	if got := nativeFile("file_create_guarded", args); got["code"] != "target_changed" {
		t.Fatalf("create existing: %v", got)
	}
	if data, _ := os.ReadFile(path); string(data) != "new" {
		t.Fatalf("create modified existing file: %q", data)
	}
	if got := nativeFile("file_change_guarded", args); got["status"] != "ok" {
		t.Fatalf("change: %v", got)
	}
	if data, _ := os.ReadFile(link); string(data) != "updated" {
		t.Fatalf("hardlink did not see update: %q", data)
	}
}

func mustJSON(t *testing.T, value string) json.RawMessage {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestFileEffectDispatch(t *testing.T) {
 path := filepath.Join(t.TempDir(), "file")
 args := map[string]json.RawMessage{"path": mustJSON(t, path)}
 if got := nativeFile("file_effect", args); got["effect"] != "create" { t.Fatalf("absent: %v", got) }
 if err := os.WriteFile(path, []byte("old"), 0600); err != nil { t.Fatal(err) }
 if got := nativeFile("file_effect", args); got["effect"] != "change" { t.Fatalf("existing: %v", got) }
 args["content_base64"] = mustJSON(t, "bmV3")
 if got := nativeFile("file_create_guarded", args); got["code"] != "target_changed" { t.Fatalf("raced create: %v", got) }
}
