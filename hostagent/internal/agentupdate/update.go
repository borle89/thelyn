// Package agentupdate implements the host-local exact-version transaction.
// The caller supplies the service-manager callbacks. Identity is not touched.
package agentupdate

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

type Request struct {
	Version     string `json:"version"`
	ArtifactURL string `json:"artifact_url"`
	SHA256      string `json:"sha256"`
	JobID       string `json:"-"` // optional internal correlation; legacy handoff remains exact
}

type Service struct {
	Restart func(context.Context) error
	// AwaitConfirmed waits for the controller to verify the replacement session,
	// and must match both version and digest for this exact transaction.
	AwaitConfirmed func(context.Context, Request) error
}

type Installer struct {
	Binary        string
	Client        *http.Client
	Timeout       time.Duration
	Service       Service
	OwnedPlatform string // nonempty only for the fixed, release-managed executable
	OnSwitch      func(Request, string)
	OnRollback    func(Request, string, error)
}

const maxBinary = 96 << 20

func syncParent(name string) error {
	d, err := os.Open(filepath.Dir(name))
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}

func lock(binary string) (*os.File, error) {
	// Lock the installation directory rather than creating a persistent lock file.
	f, err := os.Open(filepath.Dir(binary))
	if err != nil {
		return nil, err
	}
	if err = syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		f.Close()
		return nil, fmt.Errorf("agent update already active: %w", err)
	}
	return f, nil
}

func (i Installer) checked() error {
	if !filepath.IsAbs(i.Binary) || i.Service.Restart == nil || i.Service.AwaitConfirmed == nil || i.Timeout <= 0 {
		return errors.New("incomplete agent update configuration")
	}
	return nil
}

func (i Installer) Apply(ctx context.Context, req Request) error {
	u, err := url.Parse(req.ArtifactURL)
	if err != nil || u.Scheme != "https" || u.Hostname() == "" || u.User != nil || u.Fragment != "" {
		return errors.New("expected trusted HTTPS artifact URL")
	}

	return i.apply(ctx, req, func(tx context.Context) (io.ReadCloser, error) {
		client := i.Client
		if client == nil {
			client = http.DefaultClient
		}
		noRedirect := *client
		noRedirect.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
		request, err := http.NewRequestWithContext(tx, http.MethodGet, u.String(), nil)
		if err != nil {
			return nil, err
		}
		response, err := noRedirect.Do(request)
		if err != nil {
			return nil, fmt.Errorf("download staged agent: %w", err)
		}
		if response.StatusCode != http.StatusOK {
			response.Body.Close()
			return nil, fmt.Errorf("agent artifact HTTP %d", response.StatusCode)
		}
		return response.Body, nil

	})
}

// ApplyStaged accepts already downloaded bytes and never opens a network connection.
func (i Installer) ApplyStaged(ctx context.Context, req Request, payload io.Reader) error {
	return i.apply(ctx, req, func(context.Context) (io.ReadCloser, error) {
		return io.NopCloser(payload), nil
	})
}

func (i Installer) apply(ctx context.Context, req Request, source func(context.Context) (io.ReadCloser, error)) error {
	if err := i.checked(); err != nil {
		return err
	}
	l, err := lock(i.Binary)
	if err != nil {
		return err
	}
	defer l.Close()
	previous := i.Binary + ".previous"
	if _, err = os.Lstat(previous); !errors.Is(err, os.ErrNotExist) {
		if err != nil {
			return err
		}
		return errors.New("previous update requires local recovery")
	}
	if strings.TrimSpace(req.Version) == "" {
		return errors.New("expected exact agent version")
	}
	want, err := hex.DecodeString(req.SHA256)
	if err != nil || len(want) != sha256.Size {
		return errors.New("invalid agent digest")
	}
	info, err := os.Lstat(i.Binary)
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() {
		return errors.New("expected regular installed agent")
	}
	stage, err := os.CreateTemp(filepath.Dir(i.Binary), ".agent-update-*")
	if err != nil {
		return err
	}
	defer os.Remove(stage.Name())
	defer stage.Close()
	tx, cancel := context.WithTimeout(ctx, i.Timeout)
	defer cancel()
	payload, err := source(tx)
	if err != nil {
		return err
	}
	defer payload.Close()
	hash := sha256.New()
	size, err := io.Copy(io.MultiWriter(stage, hash), io.LimitReader(payload, maxBinary+1))
	if err != nil {
		return err
	}
	if size == 0 || size > maxBinary {
		return errors.New("invalid agent binary size")
	}
	if !strings.EqualFold(hex.EncodeToString(hash.Sum(nil)), req.SHA256) {
		return errors.New("agent artifact digest mismatch")
	}
	if err = stage.Chmod(info.Mode().Perm()); err != nil {
		return err
	}
	if err = stage.Sync(); err != nil {
		return err
	}
	if err = stage.Close(); err != nil {
		return err
	}
	if err = i.saveInventory(); err != nil {
		return err
	}
	if err = os.Link(i.Binary, previous); err != nil {
		return err
	}
	if err = syncParent(i.Binary); err != nil {
		return errors.Join(err, os.Remove(previous))
	}
	priorDigest := ""
	if i.OnSwitch != nil {
		priorDigest = binaryDigest(previous)
	}
	if err = os.Rename(stage.Name(), i.Binary); err != nil {
		return errors.Join(err, os.Remove(previous))
	}
	if i.OnSwitch != nil {
		i.OnSwitch(req, priorDigest)
	}
	if err = syncParent(i.Binary); err == nil {
		err = i.Service.Restart(tx)
	}
	if err == nil {
		err = i.Service.AwaitConfirmed(tx, req)
	}
	if err == nil {
		err = tx.Err()
	}
	if err == nil {
		err = i.commitInventory(req)
	}
	if err != nil {
		rollbackErr := i.restore(previous)
		if i.OnRollback != nil {
			i.OnRollback(req, priorDigest, rollbackErr)
		}
		return errors.Join(err, rollbackErr)
	}
	if err = os.Remove(previous); err != nil {
		return fmt.Errorf("verified agent but local previous binary could not be retired: %w", err)
	}
	return errors.Join(i.clearInventoryJournal(), syncParent(i.Binary))
}

// Recover rolls back an unfinished update after a supervisor restart.
// It never requires the controller to be reachable.
func (i Installer) Recover() error {
	if err := i.checked(); err != nil {
		return err
	}
	l, err := lock(i.Binary)
	if err != nil {
		return err
	}
	defer l.Close()
	previous := i.Binary + ".previous"
	if _, err = os.Lstat(previous); errors.Is(err, os.ErrNotExist) {
		return i.clearInventoryJournal()
	}
	if err != nil {
		return err
	}
	return i.restore(previous)
}

func (i Installer) restore(previous string) error {
	// Keep the rollback source until the prior service has restarted successfully.
	link := i.Binary + ".restore"
	if err := os.Remove(link); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if err := os.Link(previous, link); err != nil {
		return fmt.Errorf("preserved agent could not be prepared for rollback: %w", err)
	}
	defer os.Remove(link)
	if err := os.Rename(link, i.Binary); err != nil {
		return fmt.Errorf("could not restore prior agent: %w", err)
	}
	if err := syncParent(i.Binary); err != nil {
		return err
	}
	if err := i.restoreInventory(); err != nil {
		return err
	}
	// Do not reuse the canceled update context: rollback runs independently.
	rollback, cancel := context.WithTimeout(context.Background(), i.Timeout)
	defer cancel()
	if err := i.Service.Restart(rollback); err != nil {
		return fmt.Errorf("prior agent restored but restart failed: %w", err)
	}
	if err := os.Remove(previous); err != nil {
		return err
	}
	return errors.Join(i.clearInventoryJournal(), syncParent(i.Binary))
}
