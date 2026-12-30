// Thelyn agent updater is the deployment-owned SYSTEM one-shot.
package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"

	"thelyn/hostagent/internal/agentupdate"
	"thelyn/hostagent/internal/hostpackages"
)

var agentVersion = "dev"

func validateSystemWorker() error {
	if os.Geteuid() != 0 {
		return errors.New("the installed SYSTEM updater must run under systemd")
	}
	app := filepath.Dir(agentupdate.SystemBinary)
	for _, entry := range []struct {
		path string
		dir  bool
	}{
		{app, true},
		{agentupdate.SystemBinary, false},
		{filepath.Join(app, agentupdate.RuntimeUpdaterName), false},
	} {
		info, err := os.Lstat(entry.path)
		if err != nil || (entry.dir && !info.IsDir()) || (!entry.dir && !info.Mode().IsRegular()) ||
			info.Mode().Perm()&0022 != 0 || info.Sys().(*syscall.Stat_t).Uid != 0 {
			return errors.New("expected deployment-owned agent runtime files")
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	out, err := exec.CommandContext(ctx, "/usr/bin/systemctl", "show", "--property=User",
		"--value", agentupdate.SystemAgentUnit).Output()
	cancel()
	account := strings.TrimSpace(string(out))
	if err != nil || account == "" || account == "root" || account == "0" {
		return errors.New("expected a configured non-root agent service")
	}
	u, err := user.Lookup(account)
	if err != nil {
		u, err = user.LookupId(account)
	}
	if err != nil || u.Uid == "0" {
		return errors.New("expected a configured non-root local service account")
	}

	return nil
}

func systemWorker(recoverOnly bool) error {
	if err := validateSystemWorker(); err != nil {
		return err
	}
	app := filepath.Dir(agentupdate.SystemBinary)
	svc := agentupdate.Service{
		Restart: func(ctx context.Context) error {
			return exec.CommandContext(ctx, "/usr/bin/systemctl", "restart", agentupdate.SystemAgentUnit).Run()
		},
		AwaitConfirmed: func(context.Context, agentupdate.Request) error {
			return errors.New("controller confirmation unavailable")
		},
	}
	i := agentupdate.Installer{Binary: agentupdate.SystemBinary, Service: svc, Timeout: 40 * time.Second, OwnedPlatform: "linux-" + runtime.GOARCH}
	if recoverOnly {
		return agentupdate.RecoverSystem(agentupdate.SystemDrop, i)
	}
	job, err := agentupdate.TakeUninstall(agentupdate.SystemDrop)
	if err != nil {
		return err
	}
	if job != "" {
		// Start a transient unit outside this updater's lifetime. After= also
		// lets the existing update ExecStopPost finish before removing it.
		return exec.Command("/usr/bin/systemd-run", "--no-block", "--collect", "--unit=homelab-commander-agent-uninstall",
			"--property=After=homelab-commander-agent-update.service", "--property=TimeoutStartSec=120",
			filepath.Join(app, agentupdate.RuntimeUpdaterName), "--system-uninstall", job).Run()
	}
	return agentupdate.ActivateSystem(context.Background(), agentupdate.SystemDrop, i)
}

func systemPackageWorker() error {
	if err := validateSystemWorker(); err != nil {
		return err
	}
	raw, err := os.ReadFile("/etc/os-release")
	manager := ""
	if err == nil {
		manager = hostpackages.Manager(string(raw))
	}
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Minute)
	defer cancel()
	return agentupdate.WorkPackage(ctx, agentupdate.SystemDrop, func(ctx context.Context, r hostpackages.Request) hostpackages.Result {
		return hostpackages.Execute(ctx, r, manager, hostpackages.RunRoot)
	})
}

func run(args []string) error {
	if len(args) == 1 && args[0] == "--system-packages" {
		return systemPackageWorker()
	}
	if len(args) == 2 && args[0] == "--system-uninstall" && agentupdate.ValidUninstallID(args[1]) {
		return systemUninstall(args[1])
	}
	if len(args) != 1 || (args[0] != "--system-worker" && args[0] != "--system-recover") {
		return errors.New("expected a fixed SYSTEM worker or recovery operation")
	}
	return systemWorker(args[0] == "--system-recover")
}

func main() {
	if len(os.Args) == 2 && (os.Args[1] == "--supports-uninstall" || os.Args[1] == "--supports-package-jobs" || os.Args[1] == "--supports-update-receipts") {
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--version" {
		fmt.Println(agentVersion)
		return
	}
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
