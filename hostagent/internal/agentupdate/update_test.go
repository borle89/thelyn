package agentupdate

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestUpdate(t *testing.T) {
	for _, tc := range []struct {
		mode, want string
		restarts   int
	}{
		{"success", "next", 1}, {"bad_digest", "prior", 0}, {"offline", "prior", 2}, {"restart_error", "prior", 2},
	} {
		t.Run(tc.mode, func(t *testing.T) {
			d := t.TempDir()
			binary := filepath.Join(d, "agent")
			identity := filepath.Join(d, "identity.json")
			if err := os.WriteFile(binary, []byte("prior"), 0755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(identity, []byte("unchanged"), 0600); err != nil {
				t.Fatal(err)
			}
			server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { fmt.Fprint(w, "next") }))
			defer server.Close()
			digest := fmt.Sprintf("%x", sha256.Sum256([]byte("next")))
			if tc.mode == "bad_digest" {
				digest = fmt.Sprintf("%064d", 0)
			}
			count := 0
			req := Request{Version: "v2", ArtifactURL: server.URL + "/v2/agent", SHA256: digest}
			i := Installer{Binary: binary, Client: server.Client(), Timeout: time.Second, Service: Service{
				Restart: func(ctx context.Context) error {
					count++
					if ctx.Err() != nil {
						t.Fatal("rollback got canceled context")
					}
					if tc.mode == "restart_error" && count == 1 {
						return errors.New("failed to start candidate")
					}
					return nil
				},
				AwaitConfirmed: func(ctx context.Context, got Request) error {
					if req != got {
						t.Fatal("unexpected transaction")
					}
					if tc.mode == "offline" {
						<-ctx.Done()
						return ctx.Err()
					}
					old, err := os.ReadFile(binary + ".previous")
					if err != nil || string(old) != "prior" {
						t.Fatal("prior prematurely removed")
					}
					return nil
				},
			}}
			err := i.Apply(context.Background(), req)
			if (err == nil) != (tc.mode == "success") {
				t.Fatalf("unexpected result: %v", err)
			}
			data, _ := os.ReadFile(binary)
			if string(data) != tc.want || count != tc.restarts {
				t.Fatalf("binary=%q restarts=%d", data, count)
			}
			if _, err = os.Stat(binary + ".previous"); !os.IsNotExist(err) {
				t.Fatal("previous file not retired")
			}
			id, _ := os.ReadFile(identity)
			if string(id) != "unchanged" {
				t.Fatal("identity was modified")
			}
		})
	}
}

func TestRecoverRestoresPriorAndKeepsItIfRestartFails(t *testing.T) {
	dir := t.TempDir()
	binary := filepath.Join(dir, "agent")
	if err := os.WriteFile(binary, []byte("next"), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(binary+".previous", []byte("prior"), 0755); err != nil {
		t.Fatal(err)
	}
	fail := true
	i := Installer{Binary: binary, Timeout: time.Second, Service: Service{
		Restart: func(context.Context) error {
			if fail {
				return errors.New("no systemd")
			}
			return nil
		},
		AwaitConfirmed: func(context.Context, Request) error { return nil },
	}}
	if err := i.Recover(); err == nil {
		t.Fatal("missing restart failure")
	}
	if _, err := os.Stat(binary + ".previous"); err != nil {
		t.Fatal("failed restart removed rollback source")
	}
	fail = false
	if err := i.Recover(); err != nil {
		t.Fatal(err)
	}
	got, _ := os.ReadFile(binary)
	if string(got) != "prior" {
		t.Fatal("prior binary not restored")
	}
	if _, err := os.Stat(binary + ".previous"); !os.IsNotExist(err) {
		t.Fatal("previous file not retired")
	}
}
