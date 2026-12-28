// Explicit ordinary package updates. These are fixed package-manager operations,
// not remote shell commands or a separate policy engine.
package hostpackages

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
)

var jobPattern = regexp.MustCompile(`^[a-f0-9]{32}$`)
var namePattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9+_.:-]{0,159}$`)

type Request struct {
	JobID    string   `json:"job_id"`
	Action   string   `json:"action"`
	All      bool     `json:"all"`
	Packages []string `json:"packages"`
}
type Change struct {
	Name      string `json:"name"`
	Before    string `json:"before"`
	Candidate string `json:"candidate"`
	After     string `json:"after"`
	Status    string `json:"status"`
}
type Result struct {
	RequestDigest string   `json:"request_digest"`
	JobID         string   `json:"job_id"`
	Action        string   `json:"action"`
	Manager       string   `json:"manager"`
	Status        string   `json:"status"`
	ExitCode      int      `json:"exit_code"`
	Changes       []Change `json:"changes"`
	Changed       int      `json:"changed"`
	NotApplied    int      `json:"not_applied"`
	Unconfirmed   int      `json:"unconfirmed"`
	Truncated     bool     `json:"truncated"`
	NextOffset    *int     `json:"next_offset"`
	Reboot        string   `json:"reboot"`
}

func ValidID(id string) bool { return jobPattern.MatchString(id) }

func (r Request) Validate() error {
	if !ValidID(r.JobID) {
		return errors.New("invalid package request")
	}
	if r.Action == "refresh" {
		if r.All || len(r.Packages) != 0 {
			return errors.New("invalid refresh request")
		}
		return nil
	}
	if r.Action != "apply" || r.All == (len(r.Packages) > 0) {
		return errors.New("select packages or all")
	}
	seen := map[string]bool{}
	for _, name := range r.Packages {
		if !namePattern.MatchString(name) || seen[name] {
			return errors.New("invalid package selection")
		}
		seen[name] = true
	}
	return nil
}

func (r Request) Digest() string {
	raw, _ := json.Marshal(r)
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

func NewResult(r Request, manager, status string) Result {
	return Result{RequestDigest: r.Digest(), JobID: r.JobID, Action: r.Action, Manager: manager, Status: status, ExitCode: -1, Changes: []Change{}, Reboot: "not_checked"}
}

// Only fixed manager/probe executables are used by the privileged worker.
func executable(bin string) string {
	switch bin {
	case "apt", "apt-get", "dpkg-query", "dnf", "rpm", "apk":
		for _, dir := range []string{"/usr/bin", "/usr/sbin", "/bin", "/sbin"} {
			p := filepath.Join(dir, bin)
			if st, err := os.Stat(p); err == nil && st.Mode().IsRegular() && st.Mode().Perm()&0111 != 0 {
				return p
			}
		}
	}
	return ""
}

type boundedOutput struct {
	b         bytes.Buffer
	remaining int
	truncated bool
}

func (w *boundedOutput) Write(p []byte) (int, error) {
	n := len(p)
	keep := n
	if keep > w.remaining {
		keep = w.remaining
		w.truncated = true
	}
	if keep > 0 {
		_, _ = w.b.Write(p[:keep])
		w.remaining -= keep
	}
	return n, nil
}

// No caller environment or shell fragments are forwarded to root.
func RunRoot(ctx context.Context, bin string, args ...string) (string, int) {
	path := executable(bin)
	if path == "" {
		return "", -1
	}
	cmd := exec.CommandContext(ctx, path, args...)
	cmd.Env = []string{"PATH=/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL=C", "LANG=C", "DEBIAN_FRONTEND=noninteractive", "HOME=/root"}
	out := &boundedOutput{remaining: 4 * 1024 * 1024}
	cmd.Stdout = out
	// Raw repository/maintainer-script output is not exposed as task data.
	err := cmd.Run()
	if out.truncated {
		return "", -1
	}
	if err == nil {
		return out.b.String(), 0
	}
	if failure, ok := err.(*exec.ExitError); ok {
		return out.b.String(), failure.ExitCode()
	}
	return "", -1
}

func refreshArgs(manager string) (string, []string) {
	switch manager {
	case "apt":
		return "apt-get", []string{"-o", "APT::Update::Error-Mode=any", "update"}
	case "dnf":
		return "dnf", []string{"-y", "makecache", "--refresh"}
	case "apk":
		return "apk", []string{"update"}
	}
	return "", nil
}

func applyArgs(manager string, all bool, names []string) (string, []string) {
	switch manager {
	case "apt":
		if all {
			return "apt-get", []string{"-y", "upgrade"}
		}
		return "apt-get", append([]string{"-y", "--only-upgrade", "install"}, names...)
	case "dnf":
		return "dnf", append([]string{"-y", "upgrade"}, names...)
	case "apk":
		return "apk", append([]string{"upgrade"}, names...)
	}
	return "", nil
}

func version(ctx context.Context, manager, name string, run Command) string {
	if !namePattern.MatchString(name) {
		return ""
	}
	var bin string
	var args []string
	switch manager {
	case "apt":
		bin = "dpkg-query"
		args = []string{"-W", "-f=${Version}", name}
	case "dnf":
		bin = "rpm"
		args = []string{"-q", "--qf", "%{EPOCHNUM}:%{VERSION}-%{RELEASE}", name}
	case "apk":
		bin = "apk"
		args = []string{"info", "-v", name}
	default:
		return ""
	}
	out, code := run(ctx, bin, args...)
	if code != 0 {
		return ""
	}
	out = strings.TrimSpace(out)
	if manager == "apk" {
		if !strings.HasPrefix(out, name+"-") {
			return ""
		}
		out = strings.TrimPrefix(out, name+"-")
	}
	if len(out) == 0 || len(out) > 180 || strings.ContainsAny(out, "\r\n\x00") {
		return ""
	}
	return out
}

func normalized(v string) string { return strings.TrimPrefix(v, "0:") }

// Execute proves a change through independent installed-version readback.
// An exit code of zero, or job admission, is not an applied update.
func Execute(ctx context.Context, r Request, manager string, run Command) Result {
	result := NewResult(r, manager, "invalid")
	if err := r.Validate(); err != nil {
		return result
	}
	bin, args := refreshArgs(manager)
	if bin == "" {
		result.Status = "unsupported"
		return result
	}
	if r.Action == "refresh" {
		_, result.ExitCode = run(ctx, bin, args...)
		result.Status = "refreshed"
		if result.ExitCode != 0 {
			result.Status = "failed"
		}
		if ctx.Err() != nil {
			result.Status = "unconfirmed"
		}
		return result
	}
	report := CheckLimit(ctx, manager, run, 0)
	if report["status"] != "checked_cached" {
		result.Status = "candidate_unavailable"
		return result
	}
	candidates, ok := report["packages"].([]Candidate)
	if !ok {
		result.Status = "candidate_unavailable"
		return result
	}
	known := map[string]Candidate{}
	for _, c := range candidates {
		if !namePattern.MatchString(c.Name) || known[c.Name].Name != "" {
			result.Status = "candidate_unavailable"
			return result
		}
		known[c.Name] = c
	}
	names := append([]string{}, r.Packages...)
	if r.All {
		for name := range known {
			names = append(names, name)
		}
		sort.Strings(names)
	}
	if len(names) == 0 {
		result.Status = "no_change"
		result.ExitCode = 0
		return result
	}
	for _, name := range names {
		c, found := known[name]
		if !found {
			result.Status = "not_candidate"
			return result
		}
		installed := version(ctx, manager, name, run)
		if installed == "" || c.Available == "" || len(c.Available) > 180 {
			result.Status = "candidate_unavailable"
			return result
		}
		result.Changes = append(result.Changes, Change{Name: name, Before: installed, Candidate: c.Available, Status: "pending"})
	}
	commandNames := names
	if r.All {
		commandNames = nil
	}
	bin, args = applyArgs(manager, r.All, commandNames)
	_, result.ExitCode = run(ctx, bin, args...)
	for i := range result.Changes {
		row := &result.Changes[i]
		row.After = version(ctx, manager, row.Name, run)
		switch {
		case row.After == "":
			row.Status = "unconfirmed"
			result.Unconfirmed++
		case normalized(row.After) == normalized(row.Before):
			row.Status = "not_applied"
			result.NotApplied++
		case normalized(row.After) == normalized(row.Candidate):
			row.Status = "applied"
			result.Changed++
		default:
			row.Status = "changed_unconfirmed"
			result.Unconfirmed++
		}
	}
	st := "applied"
	if result.NotApplied > 0 {
		st = "partial"
	}
	if result.Changed == 0 {
		st = "not_applied"
	}
	if result.ExitCode != 0 {
		st = "failed"
	}
	if result.Unconfirmed > 0 || ctx.Err() != nil {
		st = "unconfirmed"
	}
	result.Status = st
	if manager == "apt" {
		if _, err := os.Stat("/var/run/reboot-required"); err == nil {
			result.Reboot = "required"
		} else {
			result.Reboot = "not_reported"
		}
	}
	return result
}
