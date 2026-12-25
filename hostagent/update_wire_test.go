package main

import (
	"context"
	"encoding/json"
	"runtime"
	"strings"
	"testing"
)

func updateWire(t *testing.T, op string, args map[string]any) []byte {
	t.Helper()
	b, err := json.Marshal(map[string]any{"type": "request", "id": "u", "operation": op, "arguments": args})
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func TestAgentUpdateWireDisabledUntilLocalIntegration(t *testing.T) {
	args := map[string]any{"version": "v0.1.0", "sha256": strings.Repeat("a", 64), "artifact_url": "https://controller.example/assets/v0.1.0/agent", "inventory": testInventory("v0.1.0", strings.Repeat("a", 64))}
	reply, effect, err := handleWithUpdates(context.Background(), updateWire(t, "update", args), agentUpdateHooks{})
	if err != nil || effect != nil || reply["result"] != nil || reply["error"] == nil {
		t.Fatalf("unexpected default update outcome: %#v %v", reply, err)
	}
}

func TestAgentUpdateWireUsesOnlyTypedCallbacks(t *testing.T) {
	ctx := context.Background()
	digest := strings.Repeat("a", 64)
	calls := 0
	healthy := false
	hooks := agentUpdateHooks{
		Stage: func(_ context.Context, r agentUpdateRequest) (func(), error) {
			if r.Version != "v0.1.0" || r.SHA256 != digest || r.ArtifactURL == "" {
				t.Fatal("wrong transaction")
			}
			return func() { calls++ }, nil
		},
		Confirm: func(_ context.Context, r agentUpdateRequest) error {
			if r.Version != agentVersion || r.SHA256 != digest || r.ArtifactURL != "" {
				t.Fatal("wrong confirmation")
			}
			healthy = true
			return nil
		},
	}
	reply, effect, err := handleWithUpdates(ctx, updateWire(t, "update", map[string]any{"version": "v0.1.0", "sha256": digest, "artifact_url": "https://controller.example/agent", "inventory": testInventory("v0.1.0", digest)}), hooks)
	if err != nil || reply["result"].(map[string]any)["status"] != "accepted" || effect == nil || calls != 0 {
		t.Fatal(reply, err)
	}
	effect()
	if calls != 1 {
		t.Fatal("expected activation only after calling returned effect")
	}
	reply, effect, err = handleWithUpdates(ctx, updateWire(t, "update_confirm", map[string]any{"version": agentVersion, "sha256": digest}), hooks)
	if err != nil || reply["result"].(map[string]any)["status"] != "confirmed" || effect != nil || !healthy {
		t.Fatal(reply, err)
	}
	reply, effect, err = handleWithUpdates(ctx, updateWire(t, "update", map[string]any{"version": "v0.1.0", "sha256": digest, "artifact_url": "https://controller.example/agent", "argv": []string{"unexpected"}}), hooks)
	if err != nil || reply["error"] == nil || effect != nil {
		t.Fatal(reply, err)
	}
}

func TestAgentHealthReportsBuildAndPlatform(t *testing.T) {
	reply, err := handle(updateWire(t, "health", map[string]any{}))
	if err != nil {
		t.Fatal(err)
	}
	got := reply["result"].(map[string]any)
	if got["version"] != agentVersion || got["platform"] != runtime.GOOS+"/"+runtime.GOARCH {
		t.Fatal(got)
	}
}

func testInventory(version, digest string) map[string]any {
	return map[string]any{"schema_version": 1, "version": version, "platform": "linux-" + runtime.GOARCH,
		"files": []map[string]string{{"path": "rootine-host-agent", "sha256": digest}}}
}

func TestOptionalReceiptWireUsesExactJob(t *testing.T) {
	job := "0123456789abcdef0123456789abcdef"
	digest := strings.Repeat("a", 64)
	hooks := agentUpdateHooks{
		UpdateReceipt: func(_ context.Context, id string) (any, error) {
			if id != job {
				t.Fatal("wrong receipt reference")
			}
			return map[string]any{"status": "not_found"}, nil
		},
		Stage: func(_ context.Context, r agentUpdateRequest) (func(), error) {
			if r.JobID != job {
				t.Fatal("wrong update correlation")
			}
			return func() {}, nil
		},
	}
	reply, effect, err := handleWithUpdates(context.Background(), updateWire(t, "update_receipt", map[string]any{"job_id": job}), hooks)
	if err != nil || effect != nil || reply["result"].(map[string]any)["status"] != "not_found" {
		t.Fatal(reply, err)
	}
	reply, effect, err = handleWithUpdates(context.Background(), updateWire(t, "update", map[string]any{
		"job_id": job, "version": "v0.1.0", "sha256": digest, "artifact_url": "https://controller.example/agent", "inventory": testInventory("v0.1.0", digest)}), hooks)
	if err != nil || effect == nil || reply["result"].(map[string]any)["status"] != "accepted" {
		t.Fatal(reply, err)
	}
	reply, effect, err = handleWithUpdates(context.Background(), updateWire(t, "update_receipt", map[string]any{"job_id": "../bad"}), hooks)
	if err != nil || effect != nil || reply["error"] == nil {
		t.Fatal(reply, err)
	}
}
