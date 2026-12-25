package main

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"sync"
	"time"

	"rootine/hostagent/internal/agentupdate"
	"rootine/hostagent/internal/hostpackages"
)

// The systemd path unit watches the fixed request marker. No command, local
// filename, unit name or service-manager parameters arrive from the controller.
const systemUpdateDrop = agentupdate.SystemDrop

func systemUpdateHooks(drop, executable string, tlsConfig *tls.Config) agentUpdateHooks {
	var flight sync.Mutex
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.TLSClientConfig = tlsConfig.Clone()
	client := &http.Client{Transport: transport}
	packageReady := func(ctx context.Context) bool {
		ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
		defer cancel()
		if err := exec.CommandContext(ctx, "/opt/homelab-commander-agent/rootine-agent-updater", "--supports-package-jobs").Run(); err != nil {
			return false
		}
		return exec.CommandContext(ctx, "/usr/bin/systemctl", "is-active", "--quiet", "homelab-commander-agent-packages.path").Run() == nil
	}
	receiptReady := func(ctx context.Context) bool {
		ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
		defer cancel()
		return exec.CommandContext(ctx, "/opt/homelab-commander-agent/rootine-agent-updater", "--supports-update-receipts").Run() == nil
	}
	return agentUpdateHooks{
		UpdateReceipt: func(ctx context.Context, job string) (any, error) {
			if !receiptReady(ctx) {
				return nil, errors.New("installed updater predates receipts")
			}
			receipt, err := agentupdate.ReadUpdateReceipt(drop, executable, job)
			if errors.Is(err, os.ErrNotExist) {
				return map[string]any{"status": "not_found"}, nil
			}
			return receipt, err
		},
		PackageReady: packageReady,
		PackageStage: func(ctx context.Context, r hostpackages.Request) error {
			if !packageReady(ctx) {
				return errors.New("installed package worker unavailable")
			}
			if !flight.TryLock() {
				return errors.New("agent update active")
			}
			defer flight.Unlock()
			return agentupdate.StagePackage(drop, r)
		},
		PackageStatus: func(id string) (hostpackages.Result, error) { return agentupdate.PackageStatus(drop, id) },
		Uninstall: func(ctx context.Context, job string) error {
			if err := exec.CommandContext(ctx, "/opt/homelab-commander-agent/rootine-agent-updater", "--supports-uninstall").Run(); err != nil {
				return errors.New("installed updater predates uninstall support")
			}
			if !flight.TryLock() {
				return errors.New("agent update active")
			}
			defer flight.Unlock()
			return agentupdate.StageUninstall(drop, job)
		},
		Stage: func(ctx context.Context, req agentUpdateRequest) (func(), error) {
			info, err := os.Lstat(drop)
			if err != nil || !info.IsDir() {
				return nil, errors.New("agent update handoff is not installed")
			}
			return func() {
				go func() {
					if !flight.TryLock() {
						return
					}
					defer flight.Unlock()
					stage, cancel := context.WithTimeout(ctx, 55*time.Second)
					defer cancel()
					ref := agentupdate.Request{Version: req.Version, ArtifactURL: req.ArtifactURL, SHA256: req.SHA256}
					if req.JobID != "" && receiptReady(stage) {
						ref.JobID = req.JobID
					}
					if err := agentupdate.PrepareSystem(stage, drop, ref, client); err != nil {
						fmt.Fprintln(os.Stderr, "Agent update could not be staged.")
					}
				}()
			}, nil
		},
		Confirm: func(_ context.Context, req agentUpdateRequest) error {
			return agentupdate.ConfirmSystem(drop, executable, agentupdate.Request{
				Version: req.Version,
				SHA256:  req.SHA256,
			})
		},
	}
}
