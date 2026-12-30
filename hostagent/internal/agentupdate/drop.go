// Linux local handoff for a fixed one-shot worker. The privileged side only
// reads regular files from one deployment-selected directory and never fetches.
package agentupdate

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"syscall"
	"time"
)

const (
	SystemDrop = "/var/lib/homelab-commander-agent"
	// V1 installed filenames are an upgrade/rollback compatibility contract.
	RuntimeAgentName    = "rootine-host-agent"
	RuntimeUpdaterName  = "rootine-agent-updater"
	SystemBinary        = "/opt/homelab-commander-agent/" + RuntimeAgentName
	SystemUpdaterBinary = "/opt/homelab-commander-agent/" + RuntimeUpdaterName
	SystemAgentUnit     = "homelab-commander-agent.service"
	requestName         = "update-request.json"
	binaryName          = "update-candidate.bin"
	activeName          = "update-active.json"
	confirmName         = "update-confirm.json"
)

var versionPattern = regexp.MustCompile(`^v?[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.-]+)?$`)
var digestPattern = regexp.MustCompile(`^[a-f0-9]{64}$`)

func validRef(r Request) bool {
	return len(r.Version) <= 64 && versionPattern.MatchString(r.Version) && digestPattern.MatchString(r.SHA256)
}

func verifyLocalELF(header []byte) bool {
	machine := map[string]byte{"amd64": 62, "arm64": 183}[runtime.GOARCH]
	return len(header) >= 20 && string(header[:6]) == "\x7fELF\x02\x01" && machine != 0 && header[18] == machine && header[19] == 0
}

func openDrop(path string) (*os.File, error) {
	before, err := os.Lstat(path)
	if err != nil || !before.IsDir() || before.Mode().Perm()&7 != 0 {
		return nil, errors.New("agent update directory unavailable")
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	after, err := f.Stat()
	if err != nil || !os.SameFile(before, after) {
		f.Close()
		return nil, errors.New("agent update directory changed")
	}
	return f, nil
}

func readAt(dir *os.File, name string) (*os.File, error) {
	fd, err := syscall.Openat(int(dir.Fd()), name, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	f := os.NewFile(uintptr(fd), name)
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		f.Close()
		return nil, errors.New("agent update handoff is not a regular file")
	}
	return f, nil
}

func unlinkAt(dir *os.File, name string) error {
	return syscall.Unlinkat(int(dir.Fd()), name)
}

func decodeAt(dir *os.File, name string) (Request, error) {
	var r Request
	f, err := readAt(dir, name)
	if err != nil {
		return r, err
	}
	defer f.Close()
	d := json.NewDecoder(io.LimitReader(f, 8193))
	d.DisallowUnknownFields()
	if err = d.Decode(&r); err != nil {
		return r, err
	}
	if d.Decode(&struct{}{}) != io.EOF || !validRef(r) || r.ArtifactURL != "" {
		return r, errors.New("invalid staged update reference")
	}
	return r, nil
}

func referenceRecord(dir *os.File, name string, r Request, mode uint32) error {
	fd, err := syscall.Openat(int(dir.Fd()), name, syscall.O_WRONLY|syscall.O_NOFOLLOW|syscall.O_CREAT|syscall.O_EXCL|syscall.O_CLOEXEC, mode)
	if err != nil {
		return err
	}
	f := os.NewFile(uintptr(fd), name)
	r.ArtifactURL = ""
	err = json.NewEncoder(f).Encode(r)
	if err == nil {
		err = f.Sync()
	}
	err = errors.Join(err, f.Close())
	if err != nil {
		_ = unlinkAt(dir, name)
	}
	return err
}

func noExisting(dir string) bool {
	for _, name := range []string{requestName, binaryName, activeName, packageRequestName, packageActiveName} {
		if _, err := os.Lstat(filepath.Join(dir, name)); !errors.Is(err, os.ErrNotExist) {
			return false
		}
	}
	return true
}

// PrepareSystem downloads as the unprivileged agent, checks the exact digest,
// and publishes the request marker last. The root worker never sees the URL.
func PrepareSystem(ctx context.Context, path string, r Request, client *http.Client) error {
	if !validRef(r) {
		return errors.New("expected exact agent update version and digest")
	}
	u, err := url.Parse(r.ArtifactURL)
	if err != nil || u.Scheme != "https" || u.Hostname() == "" || u.User != nil || u.Fragment != "" {
		return errors.New("expected HTTPS artifact")
	}
	dir, err := openDrop(path)
	if err != nil {
		return err
	}
	defer dir.Close()
	if err = syscall.Flock(int(dir.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return errors.New("another update handoff is active")
	}
	defer syscall.Flock(int(dir.Fd()), syscall.LOCK_UN)
	// A crash can leave verified bytes before the request marker is published.
	// Under the same directory lock, they do not represent a queued task.
	if _, err := os.Lstat(filepath.Join(path, requestName)); errors.Is(err, os.ErrNotExist) {
		if _, err = os.Lstat(filepath.Join(path, activeName)); errors.Is(err, os.ErrNotExist) {
			_ = unlinkAt(dir, binaryName)
		}
	}
	if !noExisting(path) {
		return errors.New("another update is pending")
	}
	// Old updaters ignore the optional sidecar; no stale reference may bind a new update.
	_ = unlinkAt(dir, updateJobName)
	if client == nil {
		client = http.DefaultClient
	}
	clientCopy := *client
	clientCopy.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u.String(), nil)
	if err != nil {
		return err
	}
	resp, err := clientCopy.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return errors.New("update artifact unavailable")
	}
	h := sha256.New()
	temp, err := os.CreateTemp(path, ".incoming-agent-")
	if err != nil {
		return err
	}
	defer os.Remove(temp.Name())
	defer temp.Close()
	n, err := io.Copy(io.MultiWriter(temp, h), io.LimitReader(resp.Body, maxBinary+1))
	if err != nil || n == 0 || n > maxBinary || hex.EncodeToString(h.Sum(nil)) != r.SHA256 {
		return errors.New("agent artifact digest or size mismatch")
	}
	var hdr [20]byte
	if _, err = temp.ReadAt(hdr[:], 0); err != nil || !verifyLocalELF(hdr[:]) {
		return errors.New("agent artifact platform mismatch")
	}
	if err = temp.Sync(); err != nil {
		return err
	}
	if err = os.Link(temp.Name(), filepath.Join(path, binaryName)); err != nil {
		return err
	}
	if ValidUninstallID(r.JobID) {
		_ = packageWrite(dir, updateJobName, updateReceiptRef{JobID: r.JobID, Version: r.Version, SHA256: r.SHA256}, 0600)
	}
	if err = referenceRecord(dir, requestName, r, 0600); err != nil {
		_ = unlinkAt(dir, binaryName)
		_ = unlinkAt(dir, updateJobName)
		return err
	}
	return dir.Sync()
}

// ConfirmSystem records proof only for the current transaction and executable.
func ConfirmSystem(path, executable string, r Request) error {
	dir, err := openDrop(path)
	if err != nil {
		return err
	}
	defer dir.Close()
	active, err := decodeAt(dir, activeName)
	if err != nil || active.Version != r.Version || active.SHA256 != r.SHA256 {
		return errors.New("agent update confirmation does not match local transaction")
	}
	bin, err := os.Open(executable)
	if err != nil {
		return err
	}
	defer bin.Close()
	h := sha256.New()
	if _, err = io.Copy(h, io.LimitReader(bin, maxBinary+1)); err != nil || hex.EncodeToString(h.Sum(nil)) != r.SHA256 {
		return errors.New("running agent digest does not match confirmed transaction")
	}
	return referenceRecord(dir, confirmName, r, 0600)
}

// ActivateSystem consumes exactly one staged request and delegates rollback to
// the transaction. The caller supplies a restart of the deployment-owned unit,
// never a command or runtime path selected by the request.
func ActivateSystem(ctx context.Context, path string, i Installer) error {
	dir, err := openDrop(path)
	if err != nil {
		return err
	}
	defer dir.Close()
	if err = syscall.Flock(int(dir.Fd()), syscall.LOCK_EX); err != nil {
		return err
	}
	defer syscall.Flock(int(dir.Fd()), syscall.LOCK_UN)
	i.Service.AwaitConfirmed = func(ctx context.Context, r Request) error {
		poll := time.NewTicker(50 * time.Millisecond)
		defer poll.Stop()
		for {
			conf, err := decodeAt(dir, confirmName)
			if err == nil && conf.Version == r.Version && strings.EqualFold(conf.SHA256, r.SHA256) {
				return nil
			}
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-poll.C:
			}
		}
	}
	if err = recoverWithReceipt(dir, i); err != nil {
		return err
	}
	_ = unlinkAt(dir, activeName)
	_ = unlinkAt(dir, confirmName)
	req, err := decodeAt(dir, requestName)
	if err != nil {
		_ = unlinkAt(dir, requestName)
		_ = unlinkAt(dir, binaryName)
		return err
	}
	staged, err := readAt(dir, binaryName)
	if err != nil {
		_ = unlinkAt(dir, requestName)
		_ = unlinkAt(dir, binaryName)
		return err
	}
	defer staged.Close()
	cleanup := true
	defer func() {
		if cleanup {
			_ = unlinkAt(dir, activeName)
			_ = unlinkAt(dir, confirmName)
			_ = unlinkAt(dir, updateJobName)
		}
	}()
	ref, refErr := readUpdateRef(dir)
	withReceipt := refErr == nil && receiptMatches(ref, req)
	if err = unlinkAt(dir, requestName); err != nil {
		return err
	}
	if err = unlinkAt(dir, binaryName); err != nil {
		return err
	}
	var header [20]byte
	if _, err = staged.ReadAt(header[:], 0); err != nil || !verifyLocalELF(header[:]) {
		return errors.New("staged artifact is not a compatible Linux executable")
	}
	if err = referenceRecord(dir, activeName, req, 0644); err != nil {
		return err
	}

	if !withReceipt {
		return i.ApplyStaged(ctx, req, staged)
	}
	req.JobID = ref.JobID
	i.OnSwitch = func(_ Request, previous string) {
		ref.Switched, ref.PreviousSHA256 = true, previous
		_ = packageWrite(dir, updateJobName, ref, 0600)
	}
	var rollbackFailed bool
	i.OnRollback = func(_ Request, previous string, restoreErr error) {
		rollbackFailed = restoreErr != nil
		if restoreErr == nil && previous != "" && binaryDigest(i.Binary) == previous {
			publishUpdateReceipt(dir, ref, "rolled_back")
		}
	}
	err = i.ApplyStaged(ctx, req, staged)
	switch {
	case err == nil && binaryDigest(i.Binary) == req.SHA256:
		publishUpdateReceipt(dir, ref, "succeeded")
	case err != nil && !ref.Switched:
		publishUpdateReceipt(dir, ref, "failed_before_switch")
	case rollbackFailed:
		// The systemd ExecStopPost recovery owns the final attempt if the
		// rollback source remains. Preserve the active transaction evidence.
		if _, e := os.Lstat(i.Binary + ".previous"); e == nil {
			cleanup = false
		} else {
			publishUpdateReceipt(dir, ref, "rollback_failed")
		}
	}
	return err
}

// RecoverSystem only restores and clears abandoned transaction markers; it does
// not consume or start a staged update request.
func RecoverSystem(path string, i Installer) error {
	dir, err := openDrop(path)
	if err != nil {
		return err
	}
	defer dir.Close()
	if err = syscall.Flock(int(dir.Fd()), syscall.LOCK_EX); err != nil {
		return err
	}
	defer syscall.Flock(int(dir.Fd()), syscall.LOCK_UN)
	if err = recoverWithReceipt(dir, i); err != nil {
		return err
	}
	_ = unlinkAt(dir, activeName)
	_ = unlinkAt(dir, confirmName)
	_ = unlinkAt(dir, updateJobName)
	return nil
}

// Stage and consume a single fixed uninstall request in the same handoff used
// by the update worker. Never permit simultaneous update or uninstall.
var uninstallID = regexp.MustCompile(`^[a-f0-9]{32}$`)

func ValidUninstallID(id string) bool { return uninstallID.MatchString(id) }

type uninstallRequest struct {
	JobID string `json:"uninstall_job"`
}

func StageUninstall(path, jobID string) error {
	if !ValidUninstallID(jobID) {
		return errors.New("invalid uninstall job")
	}
	dir, err := openDrop(path)
	if err != nil {
		return err
	}
	defer dir.Close()
	if err = syscall.Flock(int(dir.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return err
	}
	defer syscall.Flock(int(dir.Fd()), syscall.LOCK_UN)
	if !noExisting(path) {
		return errors.New("agent lifecycle request already pending")
	}
	fd, err := syscall.Openat(int(dir.Fd()), requestName, syscall.O_WRONLY|syscall.O_NOFOLLOW|syscall.O_CREAT|syscall.O_EXCL|syscall.O_CLOEXEC, 0600)
	if err != nil {
		return err
	}
	file := os.NewFile(uintptr(fd), requestName)
	err = json.NewEncoder(file).Encode(uninstallRequest{jobID})
	if err == nil {
		err = file.Sync()
	}
	err = errors.Join(err, file.Close())
	if err != nil {
		_ = unlinkAt(dir, requestName)
		return err
	}
	return dir.Sync()
}

// TakeUninstall is called only by the existing root one-shot. Ordinary update
// records are left untouched for ActivateSystem.
func TakeUninstall(path string) (string, error) {
	dir, err := openDrop(path)
	if err != nil {
		return "", err
	}
	defer dir.Close()
	if err = syscall.Flock(int(dir.Fd()), syscall.LOCK_EX); err != nil {
		return "", err
	}
	defer syscall.Flock(int(dir.Fd()), syscall.LOCK_UN)
	f, err := readAt(dir, requestName)
	if errors.Is(err, os.ErrNotExist) {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	defer f.Close()
	var r uninstallRequest
	d := json.NewDecoder(io.LimitReader(f, 8193))
	d.DisallowUnknownFields()
	if d.Decode(&r) != nil || d.Decode(&struct{}{}) != io.EOF || !ValidUninstallID(r.JobID) {
		return "", nil
	}
	for _, name := range []string{binaryName, activeName} {
		if _, err = os.Lstat(filepath.Join(path, name)); !errors.Is(err, os.ErrNotExist) {
			return "", errors.New("update still pending")
		}
	}
	if err = unlinkAt(dir, requestName); err != nil {
		return "", err
	}
	return r.JobID, dir.Sync()
}
