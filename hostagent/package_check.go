package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"os"
	"time"

	"rootine/hostagent/internal/hostpackages"
)

type packageCandidate = hostpackages.Candidate
type packageCommand = hostpackages.Command

var packageManager = hostpackages.Manager
var parsePackageCandidates = hostpackages.ParseCandidates
var runPackageCommand = hostpackages.RunRead
var checkPackages = hostpackages.Check
var checkAllPackages = hostpackages.CheckMetadataLimit

func packageCheck(ctx context.Context, args map[string]json.RawMessage) map[string]any {
	if len(args) > 2 {
		return map[string]any{"status": "invalid_arguments"}
	}
	raw, err := os.ReadFile("/etc/os-release")
	if err != nil {
		return map[string]any{"status": "unavailable", "manager": "", "metadata": "local_cache", "packages": []packageCandidate{}, "truncated": false}
	}
	timeout, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	if len(args) == 0 {
		return checkPackages(timeout, packageManager(string(raw)), runPackageCommand)
	}
	var offset int
	if json.Unmarshal(args["offset"], &offset) != nil || offset < 0 {
		return map[string]any{"status": "invalid_arguments"}
	}
	var revision string
	if len(args) == 2 && (json.Unmarshal(args["revision"], &revision) != nil || revision == "") {
		return map[string]any{"status": "invalid_arguments"}
	}
	report := checkAllPackages(timeout, packageManager(string(raw)), runPackageCommand, 0)
	rows, ok := report["packages"].([]packageCandidate)
	if !ok || report["status"] != "checked_cached" {
		return report
	}
	encoded, _ := json.Marshal(rows)
	digest := fmt.Sprintf("%x", sha256.Sum256(encoded))
	if (revision != "" && revision != digest) || offset > len(rows) {
		return map[string]any{"status": "invalid_arguments"}
	}
	end := offset + 100
	if end > len(rows) {
		end = len(rows)
	}
	for {
		report["packages"] = rows[offset:end]
		report["total"] = len(rows)
		report["revision"] = digest
		report["offset"] = offset
		report["truncated"] = end < len(rows)
		b, _ := json.Marshal(report)
		if len(b) <= 48*1024 {
			break
		}
		if end <= offset+1 {
			return map[string]any{"status": "unavailable"}
		}
		end--
	}
	return report
}
