package hostpackages

import (
	"context"
	"os"
	"os/exec"
	"regexp"
	"strings"
)

// This is a read of locally cached package metadata, never a package install,
// index refresh, OS upgrade or reboot. The caller must not interpret an empty
// result as proof that the upstream repositories are current.
type Candidate struct {
	Name      string `json:"name"`
	Installed string `json:"installed_version"`
	Available string `json:"available_version"`
	Origin    string `json:"origin,omitempty"`
	Category  string `json:"category,omitempty"`
}

var aptCandidate = regexp.MustCompile(`^([^ /]+)/(\S+)\s+(\S+)\s+\S+\s+\[upgradable from: (\S+)\]$`)
var apkCandidate = regexp.MustCompile(`^(.+)-([0-9][^ ]*)\s+<\s+(\S+)$`)
var dnfCandidate = regexp.MustCompile(`^([A-Za-z0-9_+.-]+\.[A-Za-z0-9_]+)\s+(\S+)\s+\S+$`)

func Manager(osRelease string) string {
	fields := map[string]string{}
	for _, line := range strings.Split(osRelease, "\n") {
		kv := strings.SplitN(line, "=", 2)
		if len(kv) == 2 {
			fields[kv[0]] = strings.Trim(kv[1], "\"'")
		}
	}
	for _, id := range strings.Fields(fields["ID"] + " " + fields["ID_LIKE"]) {
		switch id {
		case "debian", "ubuntu":
			return "apt"
		case "fedora", "rhel", "centos", "rocky", "almalinux":
			return "dnf"
		case "alpine":
			return "apk"
		}
	}
	return ""
}

func ParseCandidates(manager, output string) []Candidate {
	out := []Candidate{}
	for _, raw := range strings.Split(output, "\n") {
		line := strings.TrimSpace(raw)
		switch manager {
		case "apt":
			if m := aptCandidate.FindStringSubmatch(line); m != nil {
				out = append(out, Candidate{Name: m[1], Installed: m[4], Available: m[3]})
			}
		case "apk":
			if m := apkCandidate.FindStringSubmatch(line); m != nil {
				out = append(out, Candidate{Name: m[1], Installed: m[2], Available: m[3]})
			}
		case "dnf":
			if m := dnfCandidate.FindStringSubmatch(line); m != nil {
				out = append(out, Candidate{Name: m[1], Available: m[2]})
			}
		}
	}
	return out
}

type Command func(context.Context, string, ...string) (string, int)

func RunRead(ctx context.Context, bin string, args ...string) (string, int) {
	cmd := exec.CommandContext(ctx, bin, args...)
	cmd.Env = append(os.Environ(), "LC_ALL=C", "LANG=C")
	output, err := cmd.Output()
	if err == nil {
		return string(output), 0
	}
	if failure, ok := err.(*exec.ExitError); ok {
		return string(output), failure.ExitCode()
	}
	return "", -1
}

func Check(ctx context.Context, manager string, run Command) map[string]any {
	return CheckMetadataLimit(ctx, manager, run, 100)
}

// CheckLimit uses the same native cached parser for bounded UI reads and the
// root package worker. Zero limit retains all parsed candidates for readback.
func CheckLimit(ctx context.Context, manager string, run Command, limit int) map[string]any {
	report := map[string]any{"manager": manager, "status": "unavailable", "metadata": "local_cache", "packages": []Candidate{}, "truncated": false}
	if manager == "" {
		report["status"] = "unsupported"
		return report
	}
	var bin string
	var args []string
	switch manager {
	case "apt":
		bin = "apt"
		args = []string{"list", "--upgradable"}
	case "dnf":
		bin = "dnf"
		args = []string{"-q", "--cacheonly", "check-update"}
	case "apk":
		bin = "apk"
		args = []string{"--no-network", "version", "-l", "<"}
	default:
		report["status"] = "unsupported"
		return report
	}
	output, code := run(ctx, bin, args...)
	if code != 0 && !(manager == "dnf" && code == 100) {
		return report
	}
	candidates := ParseCandidates(manager, output)
	if manager == "dnf" && code == 100 && len(candidates) == 0 {
		return report
	}
	if limit > 0 && len(candidates) > limit {
		report["truncated"] = true
		candidates = candidates[:limit]
	}
	if manager == "dnf" {
		for i := range candidates {
			version, exit := run(ctx, "rpm", "-q", "--qf", "%{EPOCHNUM}:%{VERSION}-%{RELEASE}", candidates[i].Name)
			if exit == 0 {
				candidates[i].Installed = strings.TrimSpace(version)
			}
		}
	}
	report["status"] = "checked_cached"
	report["packages"] = candidates
	return report
}
