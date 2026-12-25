package main

import (
	"context"
	"rootine/hostagent/internal/hostpackages"
	"testing"
)

func TestNativePackageWire(t *testing.T) {
	id := "0123456789abcdef0123456789abcdef"
	called := 0
	hooks := agentUpdateHooks{
		PackageReady: func(context.Context) bool { return true },
		PackageStage: func(_ context.Context, r hostpackages.Request) error {
			called++
			if r.JobID != id {
				t.Fatal(r)
			}
			return nil
		},
		PackageStatus: func(job string) (hostpackages.Result, error) {
			return hostpackages.Result{JobID: job, Status: "applied"}, nil
		},
	}
	req := map[string]any{"job_id": id, "action": "apply", "all": false, "packages": []string{"fixture"}}
	reply, _, e := handleWithUpdates(context.Background(), updateWire(t, "package_worker", map[string]any{}), hooks)
	if e != nil || reply["result"].(map[string]any)["available"] != true {
		t.Fatal(reply, e)
	}
	reply, _, e = handleWithUpdates(context.Background(), updateWire(t, "package_job", req), hooks)
	if e != nil || reply["result"].(map[string]any)["status"] != "accepted" || called != 1 {
		t.Fatal(reply, e)
	}
	delete(req, "all")
	reply, _, e = handleWithUpdates(context.Background(), updateWire(t, "package_job", req), hooks)
	if e != nil || reply["error"] == nil || called != 1 {
		t.Fatal(reply, e)
	}
	reply, _, e = handleWithUpdates(context.Background(), updateWire(t, "package_job_status", map[string]any{"job_id": id}), hooks)
	if e != nil || reply["result"].(hostpackages.Result).Status != "applied" {
		t.Fatal(reply, e)
	}
}
