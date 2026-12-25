package main

import (
	"context"
	"encoding/json"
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

func packageCheck(ctx context.Context, args map[string]json.RawMessage) map[string]any {
	if len(args) != 0 {
		return map[string]any{"status": "invalid_arguments"}
	}
	raw, err := os.ReadFile("/etc/os-release")
	if err != nil {
		return map[string]any{"status": "unavailable", "manager": "", "metadata": "local_cache", "packages": []packageCandidate{}, "truncated": false}
	}
	timeout, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	return checkPackages(timeout, packageManager(string(raw)), runPackageCommand)
}
