package main

import (
	"context"
	"fmt"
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

func TestNativePackageStatusPaging(t *testing.T) {
	id := "0123456789abcdef0123456789abcdef"
	rows := make([]hostpackages.Change, 125)
	for i := range rows {
		rows[i].Name = fmt.Sprintf("pkg%03d", i)
	}
	hooks := agentUpdateHooks{PackageStatus: func(string) (hostpackages.Result, error) {
		return hostpackages.Result{JobID: id, Status: "applied", Changed: 125, Changes: rows}, nil
	}}
	for _, offset := range []int{0, 50, 100, 200} {
		args := map[string]any{"job_id": id}
		if offset != 0 {
			args["offset"] = offset
		}
		reply, _, err := handleWithUpdates(context.Background(), updateWire(t, "package_job_status", args), hooks)
		if err != nil {
			t.Fatal(err)
		}
		result := reply["result"].(hostpackages.Result)
		expected := 50
		if offset == 100 {
			expected = 25
		}
		if offset == 200 {
			expected = 0
		}
		if len(result.Changes) != expected || result.Changed != 125 || (result.NextOffset != nil) != (offset < 100) {
			t.Fatal(result)
		}
	}
	for _, value := range []any{-1, 1.5, "1", nil, true} {
		reply, _, err := handleWithUpdates(context.Background(), updateWire(t, "package_job_status", map[string]any{"job_id": id, "offset": value}), hooks)
		if err != nil || reply["error"] == nil {
			t.Fatal(reply, err)
		}
	}
}
