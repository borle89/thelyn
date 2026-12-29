package main

import (
	"context"
	"encoding/json"
	"fmt"
	"reflect"
	"testing"
)

func TestPackageManager(t *testing.T) {
	for input, want := range map[string]string{
		"ID=debian\n": "apt", "ID=ubuntu\nID_LIKE=debian": "apt",
		"ID=rocky\nID_LIKE=\"rhel fedora\"": "dnf", "ID=fedora": "dnf",
		"ID=alpine": "apk", "ID=arch": "", "ID_ALTERNATIVE=alpine": "",
	} {
		if got := packageManager(input); got != want {
			t.Errorf("%q => %q want %q", input, got, want)
		}
	}
}

func TestCachedPackageCheck(t *testing.T) {
	for _, tc := range []struct {
		manager, output string
		code            int
		command         []string
		want            packageCandidate
	}{
		{"apt", "Listing...\nopenssl/stable-security 3.0.2-2 amd64 [upgradable from: 3.0.2-1]", 0, []string{"apt", "list", "--upgradable"}, packageCandidate{Name: "openssl", Installed: "3.0.2-1", Available: "3.0.2-2"}},
		{"dnf", "\nopenssl.x86_64 1:3.0.2-2 updates\n", 100, []string{"dnf", "-q", "--cacheonly", "check-update"}, packageCandidate{Name: "openssl.x86_64", Installed: "1:3.0.2-1", Available: "1:3.0.2-2"}},
		{"apk", "Installed: Available:\nopenssl-3.0.2-r0 < 3.0.2-r1", 0, []string{"apk", "--no-network", "version", "-l", "<"}, packageCandidate{Name: "openssl", Installed: "3.0.2-r0", Available: "3.0.2-r1"}},
	} {
		t.Run(tc.manager, func(t *testing.T) {
			calls := 0
			got := checkPackages(context.Background(), tc.manager, func(_ context.Context, bin string, args ...string) (string, int) {
				calls++
				if bin == "apt-cache" {
					return "", 1
				}
				if bin == "rpm" {
					if !reflect.DeepEqual(args, []string{"-q", "--qf", "%{EPOCHNUM}:%{VERSION}-%{RELEASE}", "openssl.x86_64"}) {
						t.Fatal(args)
					}
					return "1:3.0.2-1", 0
				}
				if !reflect.DeepEqual(append([]string{bin}, args...), tc.command) {
					t.Fatal(bin, args)
				}
				return tc.output, tc.code
			})
			if got["status"] != "checked_cached" || got["metadata"] != "local_cache" || !reflect.DeepEqual(got["packages"], []packageCandidate{tc.want}) {
				t.Fatalf("%#v", got)
			}
			if calls != 1 && !((tc.manager == "dnf" || tc.manager == "apt") && calls == 2) {
				t.Fatalf("calls=%d", calls)
			}
		})
	}
}

func TestPackageCheckFailures(t *testing.T) {
	for _, tc := range []struct {
		manager, want string
		code          int
	}{{"", "unsupported", 0}, {"apt", "unavailable", 1}, {"dnf", "unavailable", 100}, {"apk", "unavailable", -1}} {
		got := checkPackages(context.Background(), tc.manager, func(_ context.Context, _ string, _ ...string) (string, int) { return "", tc.code })
		if got["status"] != tc.want {
			t.Fatal(got)
		}
	}
	got := packageCheck(context.Background(), map[string]json.RawMessage{"command": json.RawMessage("\"upgrade\"")})
	if got["status"] != "invalid_arguments" {
		t.Fatal(got)
	}
}

func TestPackageCheckPages(t *testing.T) {
	old := checkAllPackages
	defer func() { checkAllPackages = old }()
	rows := make([]packageCandidate, 120)
	for i := range rows {
		rows[i] = packageCandidate{Name: fmt.Sprintf("pkg%03d", i), Installed: "1", Available: "2"}
	}
	checkAllPackages = func(context.Context, string, packageCommand, int) map[string]any {
		return map[string]any{"status": "checked_cached", "manager": "apt", "metadata": "local_cache", "packages": rows, "truncated": false}
	}
	first := packageCheck(context.Background(), map[string]json.RawMessage{"offset": json.RawMessage("0")})
	if first["total"] != 120 || len(first["packages"].([]packageCandidate)) != 100 || first["truncated"] != true {
		t.Fatal(first)
	}
	revision, _ := json.Marshal(first["revision"])
	second := packageCheck(context.Background(), map[string]json.RawMessage{"offset": json.RawMessage("100"), "revision": revision})
	page := second["packages"].([]packageCandidate)
	if len(page) != 20 || page[19].Name != "pkg119" || second["truncated"] != false {
		t.Fatal(second)
	}
	rows[0].Available = "changed"
	if packageCheck(context.Background(), map[string]json.RawMessage{"offset": json.RawMessage("100"), "revision": revision})["status"] != "invalid_arguments" {
		t.Fatal("changed revision accepted")
	}
}
