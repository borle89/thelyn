package agentupdate

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"testing"
	"time"
)

// Use actual executable ELF test binaries with distinct bytes, the real updater
// stage/rename/restore transaction, and actual local child execution on restart.
// The isolated fixture intentionally substitutes systemd's service callback.
func TestNativeReceiptAfterActualBinarySwitchAndRollback(t *testing.T) {
	native, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	old, err := os.ReadFile(native)
	if err != nil {
		t.Fatal(err)
	}
	next := append(append([]byte{}, old...), []byte("receipt fixture candidate suffix")...)
	for _, scenario := range []struct {
		name            string
		confirm         bool
		rollbackFailure bool
		recoverSuccess  bool
		want            string
	}{
		{"success", true, false, false, "succeeded"},
		{"rollback", false, false, false, "rolled_back"},
		{"native recovery succeeds after failed first rollback restart", false, true, true, "rolled_back"},
		{"native recovery restart failure", false, true, false, "rollback_failed"},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			drop, app := t.TempDir(), t.TempDir()
			if err := os.Chmod(drop, 0700); err != nil {
				t.Fatal(err)
			}
			exe := filepath.Join(app, "rootine-host-agent")
			if err := os.WriteFile(exe, old, 0755); err != nil {
				t.Fatal(err)
			}
			inventory, err := ownedRecord("v1.0.0", "linux-"+runtime.GOARCH, digest(old))
			if err != nil {
				t.Fatal(err)
			}
			if err = jsonAtomic(filepath.Join(app, inventoryName), inventory); err != nil {
				t.Fatal(err)
			}
			srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.Write(next) }))
			req := Request{Version: "v1.1.0", ArtifactURL: srv.URL, SHA256: digest(next), JobID: "0123456789abcdef0123456789abcdef"}
			if err := PrepareSystem(context.Background(), drop, req, srv.Client()); err != nil {
				srv.Close()
				t.Fatal(err)
			}
			srv.Close()
			// The request consumed by a legacy updater remains unchanged.
			dir, err := openDrop(drop)
			if err != nil {
				t.Fatal(err)
			}
			legacy, err := decodeAt(dir, requestName)
			dir.Close()
			if err != nil || legacy.JobID != "" {
				t.Fatal("legacy handoff changed", legacy, err)
			}
			calls := 0
			service := Service{Restart: func(ctx context.Context) error {
				calls++
				switch {
				case calls == 1:
					if binaryDigest(exe) != digest(next) {
						t.Fatal("replacement bytes did not actually switch")
					}
				default:
					if binaryDigest(exe) != digest(old) {
						t.Fatal("prior bytes did not actually restore")
					}
					if scenario.rollbackFailure && (calls == 2 || !scenario.recoverSuccess) {
						return errors.New("fixture restart failed")
					}
				}
				// Actually launch the executable currently installed at the target fixture.
				if err := exec.CommandContext(ctx, exe, "-test.run=^$").Run(); err != nil {
					return err
				}
				if calls == 1 && scenario.confirm {
					return ConfirmSystem(drop, exe, req)
				}
				return nil
			}, AwaitConfirmed: func(context.Context, Request) error { return errors.New("no confirmation") }}
			installer := Installer{Binary: exe, Timeout: 2 * time.Second, OwnedPlatform: "linux-" + runtime.GOARCH, Service: service}
			err = ActivateSystem(context.Background(), drop, installer)
			if (err == nil) != scenario.confirm {
				t.Fatalf("activation result: %v", err)
			}
			if scenario.rollbackFailure {
				if _, err := ReadUpdateReceipt(drop, exe, req.JobID); err == nil {
					t.Fatal("premature terminal receipt before independent final recovery attempt")
				}
				err = RecoverSystem(drop, installer)
				if (err == nil) != scenario.recoverSuccess {
					t.Fatalf("recovery result: %v", err)
				}
			}
			receipt, err := ReadUpdateReceipt(drop, exe, req.JobID)
			if err != nil || receipt.Status != scenario.want || receipt.JobID != req.JobID || receipt.SHA256 != req.SHA256 || receipt.PreviousSHA256 != digest(old) {
				t.Fatal(receipt, err)
			}
			if scenario.want == "rolled_back" {
				if err := os.WriteFile(exe, next, 0755); err != nil {
					t.Fatal(err)
				}
				if _, err := ReadUpdateReceipt(drop, exe, req.JobID); err == nil {
					t.Fatal("wrong running binary credited as restored")
				}
			}
		})
	}
}
