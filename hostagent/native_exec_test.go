package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func execResult(t *testing.T, args map[string]any) map[string]any {
	t.Helper()
	raw, err := json.Marshal(map[string]any{"type": "request", "id": "test-exec", "operation": "host_exec", "arguments": args})
	if err != nil {
		t.Fatal(err)
	}
	reply, err := handle(raw)
	if err != nil || reply["error"] != nil {
		t.Fatalf("native command dispatch failed: %v", err)
	}
	return reply["result"].(map[string]any)
}

func output(t *testing.T, result map[string]any, field string) []byte {
	t.Helper()
	raw, err := base64.StdEncoding.DecodeString(result[field].(string))
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func TestNativeExecGeneralShellAndArgv(t *testing.T) {
	folder := t.TempDir()
	result := execResult(t, map[string]any{
		"argv": []string{"/bin/sh", "-c", "printf '%s' \"$FIXTURE\" | tr a-z A-Z; printf 'error' >&2; pwd; exit 7"},
		"cwd":  folder, "env": map[string]string{"FIXTURE": "hello"},
	})
	if result["status"] != "exited" || result["exit_code"] != 7 || result["signal"] != nil {
		t.Fatalf("wrong exit result: %v", result["status"])
	}
	if got := string(output(t, result, "stdout_base64")); !strings.HasPrefix(got, "HELLO") || !strings.Contains(got, folder) {
		t.Fatal("pipe, environment or working directory failed")
	}
	if got := string(output(t, result, "stderr_base64")); got != "error" {
		t.Fatal("stderr was not separate")
	}
	result = execResult(t, map[string]any{"argv": []string{"/bin/echo", "literal; $HOME"}})
	if string(output(t, result, "stdout_base64")) != "literal; $HOME\n" || result["exit_code"] != 0 {
		t.Fatal("argv was interpreted as shell source")
	}
}

func TestNativeExecEnvironmentPath(t *testing.T) {
	folder := t.TempDir()
	if err := os.WriteFile(filepath.Join(folder, "fixture-native-command"), []byte("#!/bin/sh\nprintf path-ok"), 0755); err != nil {
		t.Fatal(err)
	}
	result := execResult(t, map[string]any{"argv": []string{"fixture-native-command"},
		"cwd": folder, "env": map[string]string{"PATH": "."}})
	if result["status"] != "exited" || string(output(t, result, "stdout_base64")) != "path-ok" {
		t.Fatal("explicit PATH was not used for executable lookup")
	}
}

func TestNativeExecTimeoutAndOutputBounds(t *testing.T) {
	start := time.Now()
	result := runNativeExec(context.Background(), nativeExecArguments{Argv: []string{"/bin/sh", "-c", "sleep 10 & wait"}, Timeout: 1})
	if result["status"] != "timed_out" || result["exit_code"] != nil || time.Since(start) > 5*time.Second {
		t.Fatal("timeout was not bounded or misreported as an ordinary exit")
	}
	result = execResult(t, map[string]any{"argv": []string{"/bin/sh", "-c", "head -c 20000 /dev/zero; head -c 20000 /dev/zero >&2"}})
	for _, field := range []string{"stdout", "stderr"} {
		if result[field+"_truncated"] != true || len(output(t, result, field+"_base64")) != nativeExecOutputLimit {
			t.Fatal("output bound or truncation indicator failed")
		}
	}
	if result["status"] != "exited" || result["exit_code"] != 0 {
		t.Fatal("truncation incorrectly changed command exit")
	}
}

func TestNativeExecMalformedAndStartFailure(t *testing.T) {
	for _, raw := range []string{
		`{"argv":[]}`, `{"argv":["echo",null]}`, `{"argv":["echo"],"env":{"X":null}}`,
		`{"argv":["echo"],"cwd":null}`, `{"argv":["echo"],"timeout_seconds":null}`,
		`{"argv":["echo"],"timeout_seconds":36}`, `{"argv":["echo"],"unexpected":1}`,
	} {
		var fields map[string]json.RawMessage
		if err := json.Unmarshal([]byte(raw), &fields); err != nil {
			t.Fatal(err)
		}
		if _, ok := parseNativeExec(fields); ok {
			t.Fatal("invalid transport arguments accepted")
		}
	}
	result := execResult(t, map[string]any{"argv": []string{filepath.Join(t.TempDir(), "not-existent")}})
	if result["status"] != "start_failed" || result["exit_code"] != nil || result["failure"] != "not_found" {
		t.Fatal("failed process creation was reported as an exit")
	}
}
