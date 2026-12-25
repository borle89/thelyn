package agentupdate

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"
)

func fakeLinuxBinary(contents string) []byte {
	p := make([]byte, 20)
	copy(p, "\x7fELF\x02\x01")
	p[18] = map[string]byte{"amd64": 62, "arm64": 183}[runtime.GOARCH]
	return append(p, []byte(contents)...)
}

func digest(data []byte) string {
	d := sha256.Sum256(data)
	return hex.EncodeToString(d[:])
}

func TestSystemOneShotLifecycle(t *testing.T) {
	for _, test := range []struct {
		name      string
		confirm   bool
		wantNew   bool
		restarts  int
		intercept func(string) error
	}{
		{name: "healthy replacement", confirm: true, wantNew: true, restarts: 1},
		{name: "no controller confirmation, restores locally", restarts: 2},
		{name: "tampered staged bytes rejected", intercept: func(path string) error {
			return os.WriteFile(filepath.Join(path, binaryName), fakeLinuxBinary("tampered"), 0600)
		}},
		{name: "symlink staged bytes rejected", intercept: func(path string) error {
			if err := os.Remove(filepath.Join(path, binaryName)); err != nil {
				return err
			}
			return os.Symlink(filepath.Join(path, "old"), filepath.Join(path, binaryName))
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			drop := t.TempDir()
			if err := os.Chmod(drop, 0700); err != nil {
				t.Fatal(err)
			}
			app := t.TempDir()
			old, newBin := fakeLinuxBinary("v1.0.0"), fakeLinuxBinary("v1.1.0")
			server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Write(newBin)
			}))
			defer server.Close()
			exe := filepath.Join(app, "rootine-host-agent")
			if err := os.WriteFile(exe, old, 0755); err != nil {
				t.Fatal(err)
			}
			inventory := filepath.Join(app, inventoryName)
			oldRecord, err := ownedRecord("v1.0.0", "linux-"+runtime.GOARCH, digest(old))
			if err != nil {
				t.Fatal(err)
			}
			if err = jsonAtomic(inventory, oldRecord); err != nil {
				t.Fatal(err)
			}
			req := Request{Version: "v1.1.0", ArtifactURL: server.URL, SHA256: digest(newBin)}
			if err := PrepareSystem(context.Background(), drop, req, server.Client()); err != nil {
				t.Fatal(err)
			}
			if test.intercept != nil {
				if err := test.intercept(drop); err != nil {
					t.Fatal(err)
				}
			}
			server.Close() // Privileged phase cannot rely on the artifact server/network.
			restarts := 0
			service := Service{Restart: func(context.Context) error {
				restarts++
				if !test.confirm || restarts != 1 {
					return nil
				}
				wrong := req
				wrong.Version = "v9.9.9"
				if err := ConfirmSystem(drop, exe, wrong); err == nil {
					t.Fatal("mismatched transaction accepted")
				}
				return ConfirmSystem(drop, exe, req)
			}}
			err = ActivateSystem(context.Background(), drop, Installer{
				Binary: exe, Timeout: 150 * time.Millisecond, Service: service,
				OwnedPlatform: "linux-" + runtime.GOARCH,
			})
			if (err == nil) != test.wantNew {
				t.Fatalf("unexpected activation result: %v", err)
			}
			if restarts != test.restarts {
				t.Fatalf("restarts=%d want %d", restarts, test.restarts)
			}
			data, err := os.ReadFile(exe)
			if err != nil || (test.wantNew && digest(data) != digest(newBin)) ||
				(!test.wantNew && digest(data) != digest(old)) {
				t.Fatalf("installed bytes incorrect: %v", err)
			}
			payload, err := os.ReadFile(inventory)
			var active ownedInventory
			if err != nil || json.Unmarshal(payload, &active) != nil || len(active.Files) != 1 ||
				active.Files[0].SHA256 != digest(data) {
				t.Fatalf("inventory did not follow active executable: %s (%v)", payload, err)
			}
			if (active.Version == req.Version) != test.wantNew {
				t.Fatalf("wrong active inventory version: %s", active.Version)
			}
			for _, name := range []string{requestName, binaryName, activeName, confirmName} {
				if _, err := os.Lstat(filepath.Join(drop, name)); !os.IsNotExist(err) {
					t.Fatalf("%s still exists", name)
				}
			}
		})
	}
}

func TestUninstallHandoff(t *testing.T) {
	path := t.TempDir()
	if err := os.Chmod(path, 0700); err != nil {
		t.Fatal(err)
	}
	job := "0123456789abcdef0123456789abcdef"
	if err := StageUninstall(path, job); err != nil {
		t.Fatal(err)
	}
	if err := StageUninstall(path, job); err == nil {
		t.Fatal("duplicate staged")
	}
	if got, err := TakeUninstall(path); err != nil || got != job {
		t.Fatal(got, err)
	}
	if got, err := TakeUninstall(path); err != nil || got != "" {
		t.Fatal(got, err)
	}
}
