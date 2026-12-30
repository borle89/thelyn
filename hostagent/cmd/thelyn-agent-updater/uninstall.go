package main

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"

	"thelyn/hostagent/internal/agentupdate"
)

const uninstallDomain = "commander-agent-uninstall-v1\x00"

var uninstallUnits = []string{"homelab-commander-agent.service", "homelab-commander-agent-update.service", "homelab-commander-agent-update.path"}
var packageUnits = []string{"homelab-commander-agent-packages.service", "homelab-commander-agent-packages.path"}
var uninstallAppNames = map[string]bool{agentupdate.RuntimeAgentName: true, agentupdate.RuntimeUpdaterName: true, "owned-files.json": true, "installer-files.json": true, "server-ca.pem": true, "created-account": true}

type uninstallIdentity struct {
	Server string `json:"server"`
	ID     string `json:"agent_id"`
	Key    string `json:"key"`
}

func readUninstallFile(path string, limit int64, owner *uint32) ([]byte, error) {
	fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	f := os.NewFile(uintptr(fd), path)
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || (owner != nil && (info.Sys().(*syscall.Stat_t).Uid != *owner || info.Mode().Perm()&0022 != 0)) {
		return nil, errors.New("invalid installed file")
	}
	raw, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil || int64(len(raw)) > limit {
		return nil, errors.New("invalid installed file size")
	}
	return raw, nil
}

func readUninstallIdentity(state string) (uninstallIdentity, error) {
	var id uninstallIdentity
	raw, err := readUninstallFile(filepath.Join(state, "identity.json"), 65536, nil)
	if err != nil || json.Unmarshal(raw, &id) != nil || !regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$`).MatchString(id.ID) {
		return id, errors.New("invalid enrolled identity")
	}
	key, err := base64.RawURLEncoding.Strict().DecodeString(id.Key)
	u, e := url.Parse(id.Server)
	if err != nil || len(key) != ed25519.SeedSize || e != nil || u.Hostname() == "" || u.User != nil || (u.Scheme != "https" && u.Scheme != "http") || (u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.Fragment != "" {
		return id, errors.New("invalid enrolled identity")
	}
	return id, nil
}

func receiptBody(id uninstallIdentity, job, status string) []byte {
	seed, _ := base64.RawURLEncoding.Strict().DecodeString(id.Key)
	signature := ed25519.Sign(ed25519.NewKeyFromSeed(seed), []byte(uninstallDomain+id.ID+"\x00"+job+"\x00"+status))
	body, _ := json.Marshal(map[string]string{"agent_id": id.ID, "uninstall_job": job, "status": status, "signature": base64.RawURLEncoding.EncodeToString(signature)})
	return body
}

// Save only the signed receipt, never the enrollment private key. The
// fixed local replay script removes its root-only outbox on acknowledgment.
func saveReceiptRetry(id uninstallIdentity, job, status string, ca []byte) (string, error) {
	dir := filepath.Join("/var/lib", "homelab-commander-agent-uninstall-"+job)
	if err := os.Mkdir(dir, 0700); err != nil {
		return "", err
	}
	u, _ := url.Parse(id.Server)
	u.Path = "/agent/enroll"
	for name, data := range map[string][]byte{"receipt.json": receiptBody(id, job, status), "url": []byte(u.String()), "ca.pem": ca} {
		if err := os.WriteFile(filepath.Join(dir, name), data, 0600); err != nil {
			return "", err
		}
	}
	script := `#!/bin/sh
set -eu
cd -- "$(dirname -- "$0")"
set --
if [ -s ca.pem ]; then set -- --cacert ca.pem; fi
response=$(curl -q --fail --silent --show-error --max-time 15 "$@" -H 'Content-Type: application/json' --data-binary @receipt.json --url "$(cat url)")
printf '%s' "$response" | grep -Eq '^\{"status": ?"(completed|failed)"\}$'
rm -- receipt.json ca.pem url retry.sh
cd /
rmdir -- "` + dir + `"
printf '%s\n' 'Thelyn acknowledged signed uninstall receipt.'
`
	if err := os.WriteFile(filepath.Join(dir, "retry.sh"), []byte(script), 0700); err != nil {
		return "", err
	}
	return filepath.Join(dir, "retry.sh"), nil
}
func uninstallReceipt(ctx context.Context, id uninstallIdentity, job, status string, ca []byte) error {
	body := receiptBody(id, job, status)
	u, _ := url.Parse(id.Server)
	u.Path = "/agent/enroll"
	tr := http.DefaultTransport.(*http.Transport).Clone()
	tr.TLSClientConfig = &tls.Config{MinVersion: tls.VersionTLS12}
	if len(ca) > 0 {
		roots, err := x509.SystemCertPool()
		if err != nil || roots == nil {
			roots = x509.NewCertPool()
		}
		if !roots.AppendCertsFromPEM(ca) {
			return errors.New("invalid installed CA")
		}
		tr.TLSClientConfig.RootCAs = roots
	}
	defer tr.CloseIdleConnections()
	client := &http.Client{Transport: tr, Timeout: 5 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	for ctx.Err() == nil {
		req, err := http.NewRequestWithContext(ctx, "POST", u.String(), bytes.NewReader(body))
		if err != nil {
			return err
		}
		req.Header.Set("Content-Type", "application/json")
		if resp, err := client.Do(req); err == nil {
			var reply map[string]string
			err = json.NewDecoder(io.LimitReader(resp.Body, 4096)).Decode(&reply)
			resp.Body.Close()
			if resp.StatusCode == 200 && err == nil && reply["status"] == status {
				return nil
			}
			if resp.StatusCode >= 400 && resp.StatusCode < 500 {
				return errors.New("uninstall receipt rejected")
			}
		}
		select {
		case <-ctx.Done():
		case <-time.After(time.Second):
		}
	}
	return errors.New("uninstall receipt not confirmed")
}

func validateUninstallOwned(app, units, state string) (string, error) {
	var root uint32
	info, err := os.Lstat(app)
	if err != nil || !info.IsDir() || info.Sys().(*syscall.Stat_t).Uid != 0 || info.Mode().Perm()&0022 != 0 {
		return "", errors.New("deployment-owned agent directory unavailable")
	}
	entries, err := os.ReadDir(app)
	if err != nil {
		return "", err
	}
	for _, entry := range entries {
		if !uninstallAppNames[entry.Name()] || !entry.Type().IsRegular() {
			return "", errors.New("unexpected agent application file; review locally")
		}
	}
	raw, err := readUninstallFile(filepath.Join(app, "installer-files.json"), 8192, &root)
	if err != nil {
		return "", err
	}
	var inv struct {
		Files []struct {
			Path string `json:"path"`
			SHA  string `json:"sha256"`
		} `json:"files"`
	}
	if json.Unmarshal(raw, &inv) != nil || (len(inv.Files) != 4 && len(inv.Files) != 6) {
		return "", errors.New("installer ownership inventory unavailable")
	}
	expected := map[string]bool{agentupdate.RuntimeUpdaterName: true}
	for _, unit := range uninstallUnits {
		expected[unit] = true
	}
	if len(inv.Files) == 6 {
		for _, unit := range packageUnits {
			expected[unit] = true
		}
	} else {
		for _, unit := range packageUnits {
			if _, e := os.Lstat(filepath.Join(units, unit)); !errors.Is(e, os.ErrNotExist) {
				return "", errors.New("unrecorded package worker unit")
			}
		}
	}
	for _, file := range inv.Files {
		if !expected[file.Path] {
			return "", errors.New("unexpected installation inventory entry")
		}
		delete(expected, file.Path)
		path := filepath.Join(units, file.Path)
		if file.Path == agentupdate.RuntimeUpdaterName {
			path = filepath.Join(app, file.Path)
		}
		data, err := readUninstallFile(path, 128<<20, &root)
		sum := sha256.Sum256(data)
		if err != nil || hex.EncodeToString(sum[:]) != file.SHA {
			return "", errors.New("installed unit/updater differs from ownership inventory")
		}
	}
	if len(expected) != 0 {
		return "", errors.New("incomplete installation inventory")
	}
	stateInfo, err := os.Lstat(state)
	if err != nil || !stateInfo.IsDir() {
		return "", errors.New("agent state is not its dedicated directory")
	}
	device := stateInfo.Sys().(*syscall.Stat_t).Dev
	err = filepath.WalkDir(state, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		info, e := d.Info()
		if e != nil {
			return e
		}
		if info.Sys().(*syscall.Stat_t).Dev != device {
			return errors.New("mount inside agent state; review locally")
		}
		return nil
	})
	if err != nil {
		return "", err
	}
	account := ""
	if data, err := readUninstallFile(filepath.Join(app, "created-account"), 512, &root); err == nil {
		fields := strings.Split(strings.TrimSpace(string(data)), ":")
		if len(fields) != 2 {
			return "", errors.New("invalid created-account ownership")
		}
		u, err := user.Lookup(fields[0])
		if err != nil || u.Uid != fields[1] || u.Uid == "0" || u.HomeDir != state {
			return "", errors.New("created account changed; review locally")
		}
		account = u.Username
	} else if !errors.Is(err, os.ErrNotExist) {
		return "", err
	}
	return account, nil
}

type systemCommand func(context.Context, string, ...string) error

func runUninstallCommand(ctx context.Context, command string, args ...string) error {
	return exec.CommandContext(ctx, command, args...).Run()
}

func removeUninstallOwned(ctx context.Context, app, units, state, account string, run systemCommand) error {
	ownedUnits := append([]string{}, uninstallUnits...)
	paths := []string{uninstallUnits[2], uninstallUnits[0]}
	if _, err := os.Lstat(filepath.Join(units, packageUnits[1])); err == nil {
		ownedUnits = append(ownedUnits, packageUnits...)
		paths = append(paths, packageUnits[1])
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	for _, unit := range paths {
		if err := run(ctx, "/usr/bin/systemctl", "disable", "--now", unit); err != nil {
			return fmt.Errorf("stop/disable %s: %w", unit, err)
		}
	}
	if err := run(ctx, "/usr/bin/systemctl", "stop", uninstallUnits[1]); err != nil {
		return err
	}
	if len(ownedUnits) > len(uninstallUnits) {
		if err := run(ctx, "/usr/bin/systemctl", "stop", packageUnits[0]); err != nil {
			return err
		}
	}
	// Do not touch the transient uninstall unit itself; systemd collects it
	// after the currently running executable returns.
	for _, unit := range ownedUnits {
		if err := os.Remove(filepath.Join(units, unit)); err != nil {
			return err
		}
	}
	if err := run(ctx, "/usr/bin/systemctl", "daemon-reload"); err != nil {
		return err
	}
	if account != "" {
		if err := run(ctx, "/usr/sbin/userdel", "--", account); err != nil {
			return err
		}
	}
	if err := os.RemoveAll(state); err != nil {
		return err
	}
	for _, name := range []string{"server-ca.pem", "created-account", "owned-files.json", "installer-files.json", agentupdate.RuntimeAgentName, agentupdate.RuntimeUpdaterName} {
		if err := os.Remove(filepath.Join(app, name)); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
	}
	return os.Remove(app)
}

func systemUninstall(job string) error {
	if os.Geteuid() != 0 || !agentupdate.ValidUninstallID(job) {
		return errors.New("root and fixed uninstall job are required")
	}
	app, state, units := filepath.Dir(agentupdate.SystemBinary), agentupdate.SystemDrop, "/etc/systemd/system"
	id, err := readUninstallIdentity(state)
	if err != nil {
		return err
	}
	var root uint32
	ca, err := readUninstallFile(filepath.Join(app, "server-ca.pem"), 65536, &root)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	account, err := validateUninstallOwned(app, units, state)
	if err == nil {
		ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
		err = removeUninstallOwned(ctx, app, units, state, account, runUninstallCommand)
		cancel()
	}
	status := "completed"
	if err != nil {
		status = "failed"
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	receiptErr := uninstallReceipt(ctx, id, job, status, ca)
	if receiptErr != nil {
		fmt.Fprintln(os.Stderr, "Local cleanup result:", status, "; Thelyn receipt not confirmed. Registration retained until authenticated receipt.")
		retry, retryErr := saveReceiptRetry(id, job, status, ca)
		if retryErr != nil {
			return errors.Join(err, receiptErr, retryErr)
		}
		fmt.Fprintln(os.Stderr, "Retry signed receipt locally:", retry)
	}
	return errors.Join(err, receiptErr)
}
