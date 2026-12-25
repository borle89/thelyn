package hostpackages

import (
	"context"
	"reflect"
	"testing"
)

const id = "0123456789abcdef0123456789abcdef"

func TestPackageSelection(t *testing.T) {
	for _, r := range []Request{
		{JobID: id, Action: "apply", Packages: []string{"-o"}}, {JobID: id, Action: "apply", Packages: []string{"x;sh"}},
		{JobID: id, Action: "apply", All: true, Packages: []string{"x"}}, {JobID: id, Action: "apply"},
		{JobID: "../x", Action: "refresh"}, {JobID: id, Action: "refresh", All: true},
	} {
		if r.Validate() == nil {
			t.Fatalf("invalid request admitted: %#v", r)
		}
	}
	for _, r := range []Request{{JobID: id, Action: "apply", Packages: []string{"openssl", "libfoo:amd64"}}, {JobID: id, Action: "apply", All: true}, {JobID: id, Action: "refresh"}} {
		if err := r.Validate(); err != nil {
			t.Fatal(err)
		}
	}
}
func TestAPTActualVersionReadback(t *testing.T) {
	for _, tc := range []struct {
		after, expect string
		code          int
	}{
		{"1.1", "applied", 0}, {"1.0", "not_applied", 0}, {"1.2", "unconfirmed", 0}, {"1.0", "failed", 100},
	} {
		applied := false
		run := func(_ context.Context, bin string, args ...string) (string, int) {
			switch bin {
			case "apt":
				return "sample/stable 1.1 amd64 [upgradable from: 1.0]", 0
			case "dpkg-query":
				if applied {
					return tc.after, 0
				}
				return "1.0", 0
			case "apt-get":
				if !reflect.DeepEqual(args, []string{"-y", "--only-upgrade", "install", "sample"}) {
					t.Fatal(args)
				}
				applied = true
				return "", tc.code
			default:
				t.Fatal(bin)
				return "", 1
			}
		}
		got := Execute(context.Background(), Request{JobID: id, Action: "apply", Packages: []string{"sample"}}, "apt", run)
		if !applied || got.Status != tc.expect || got.Changes[0].After != tc.after || got.Changes[0].Before != "1.0" {
			t.Fatalf("%#v", got)
		}
	}
}
func TestUnselectedPackageAndRefresh(t *testing.T) {
	calls := 0
	run := func(_ context.Context, bin string, args ...string) (string, int) {
		calls++
		if bin == "apt" {
			return "sample/stable 1.1 amd64 [upgradable from: 1.0]", 0
		}
		t.Fatalf("unexpected execution %s %v", bin, args)
		return "", 1
	}
	got := Execute(context.Background(), Request{JobID: id, Action: "apply", Packages: []string{"not-an-installed-candidate"}}, "apt", run)
	if got.Status != "not_candidate" || calls != 1 {
		t.Fatal(got, calls)
	}
	for manager, expected := range map[string][]string{
		"apt": {"apt-get", "-o", "APT::Update::Error-Mode=any", "update"}, "dnf": {"dnf", "-y", "makecache", "--refresh"}, "apk": {"apk", "update"},
	} {
		got = Execute(context.Background(), Request{JobID: id, Action: "refresh"}, manager, func(_ context.Context, bin string, args ...string) (string, int) {
			if !reflect.DeepEqual(append([]string{bin}, args...), expected) {
				t.Fatal(bin, args)
			}
			return "", 0
		})
		if got.Status != "refreshed" {
			t.Fatal(got)
		}
	}
}
func TestDNFAndAPKSelectedReadback(t *testing.T) {
	for _, manager := range []string{"dnf", "apk"} {
		changed := false
		name := "sample"
		if manager == "dnf" {
			name = "sample.x86_64"
		}
		run := func(_ context.Context, bin string, args ...string) (string, int) {
			switch {
			case manager == "dnf" && bin == "dnf" && len(args) > 0 && args[0] == "-q":
				return "sample.x86_64 1:1.1-1 updates", 100
			case manager == "dnf" && bin == "rpm":
				if changed {
					return "1:1.1-1", 0
				}
				return "1:1.0-1", 0
			case manager == "dnf" && bin == "dnf":
				if !reflect.DeepEqual(args, []string{"-y", "upgrade", "sample.x86_64"}) {
					t.Fatal(args)
				}
				changed = true
				return "", 0
			case manager == "apk" && bin == "apk" && len(args) > 0 && args[0] == "--no-network":
				return "sample-1.0-r0 < 1.1-r0", 0
			case manager == "apk" && bin == "apk" && len(args) > 0 && args[0] == "info":
				if changed {
					return "sample-1.1-r0", 0
				}
				return "sample-1.0-r0", 0
			case manager == "apk" && bin == "apk" && len(args) > 0 && args[0] == "upgrade":
				if !reflect.DeepEqual(args, []string{"upgrade", "sample"}) {
					t.Fatal(args)
				}
				changed = true
				return "", 0
			}
			t.Fatal(bin, args)
			return "", 1
		}
		got := Execute(context.Background(), Request{JobID: id, Action: "apply", Packages: []string{name}}, manager, run)
		if got.Status != "applied" || got.Changed != 1 || !changed {
			t.Fatal(got)
		}
	}
}
