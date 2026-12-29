package hostpackages

import (
	"context"
	"net/url"
	"regexp"
	"sort"
	"strings"
)

var candidateName = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9+.:_-]*$`)
var priority = regexp.MustCompile(`^-?[0-9]+$`)

func sourceCategory(host string) string {
	switch {
	case host == "download.docker.com":
		return "docker"
	case host == "download.proxmox.com" || host == "enterprise.proxmox.com":
		return "proxmox"
	case host == "deb.debian.org" || host == "security.debian.org" || host == "archive.debian.org" || host == "archive.ubuntu.com" || host == "security.ubuntu.com" || strings.HasSuffix(host, ".archive.ubuntu.com"):
		return "linux"
	default:
		return "unknown"
	}
}

// Parse apt-cache policy for exactly the selected available version. Never expose
// URLs (they can contain credentials), or assume package names imply provenance.
func enrichPolicy(rows []Candidate, output string) {
	byName := map[string][]int{}
	for i, row := range rows {
		byName[row.Name] = append(byName[row.Name], i)
	}
	found := map[int]map[string]bool{}
	current := []int(nil)
	active := []int(nil)
	for _, raw := range strings.Split(output, "\n") {
		line := strings.TrimSpace(raw)
		if line == "" {
			continue
		}
		if raw[0] != ' ' && raw[0] != '\t' && strings.HasSuffix(line, ":") {
			name := strings.TrimSuffix(line, ":")
			current = byName[name]
			active = nil
			continue
		}
		f := strings.Fields(line)
		if len(f) == 3 && f[0] == "***" {
			f = f[1:]
		}
		if len(f) == 2 && priority.MatchString(f[1]) {
			active = nil
			for _, i := range current {
				if rows[i].Available == f[0] {
					active = append(active, i)
				}
			}
			continue
		}
		if len(f) < 3 || !priority.MatchString(f[0]) {
			continue
		}
		u, err := url.Parse(f[1])
		if err != nil {
			continue
		}
		host := strings.ToLower(u.Hostname())
		if u.Scheme != "https" && u.Scheme != "http" {
			if !strings.HasPrefix(f[1], "/var/lib/dpkg/status") {
				host = "unknown"
			} else {
				continue
			}
		}
		if host == "" {
			host = "unknown"
		}
		for _, i := range active {
			if found[i] == nil {
				found[i] = map[string]bool{}
			}
			found[i][host] = true
		}
	}
	for i, hosts := range found {
		names := []string{}
		category := ""
		for host := range hosts {
			cat := sourceCategory(host)
			if category == "" {
				category = cat
			} else if category != cat {
				category = "unknown"
			}
			// Only expose known public repository labels; private hosts remain unknown.
			if cat != "unknown" {
				names = append(names, host)
			}
		}
		sort.Strings(names)
		rows[i].Category = category
		if len(names) == len(hosts) {
			rows[i].Origin = strings.Join(names, ", ")
		}
	}
}

// The package worker deliberately uses CheckLimit, not metadata reads. A failing
// provenance lookup cannot suppress otherwise valid cached package candidates.
func CheckMetadataLimit(ctx context.Context, manager string, run Command, limit int) map[string]any {
	report := CheckLimit(ctx, manager, run, limit)
	rows, ok := report["packages"].([]Candidate)
	if !ok || report["status"] != "checked_cached" || manager != "apt" {
		return report
	}
	for i := 0; i < len(rows); i += 100 {
		end := i + 100
		if end > len(rows) {
			end = len(rows)
		}
		args := []string{"policy"}
		for _, row := range rows[i:end] {
			if candidateName.MatchString(row.Name) {
				args = append(args, row.Name)
			}
		}
		if len(args) == 1 {
			continue
		}
		out, code := run(ctx, "apt-cache", args...)
		if code == 0 {
			enrichPolicy(rows[i:end], out)
		}
	}
	return report
}
