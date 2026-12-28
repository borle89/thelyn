// Durable on-demand handoff using the existing deployment-owned Agent drop.
package agentupdate

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"reflect"
	"syscall"

	"rootine/hostagent/internal/hostpackages"
)

const packageRequestName = "package-request.json"
const packageActiveName = "package-active.json"

func packageResultName(id string) string { return "package-result-" + id + ".json" }

func readPackageJSON(dir *os.File, name string, value any, limit int64) error {
	f, err := readAt(dir, name)
	if err != nil {
		return err
	}
	defer f.Close()
	raw, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil || int64(len(raw)) > limit {
		return errors.New("invalid package state")
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.DisallowUnknownFields()
	if err = d.Decode(value); err != nil {
		return err
	}
	if d.Decode(&struct{}{}) != io.EOF {
		return errors.New("invalid package state")
	}
	return nil
}

// Publish complete JSON atomically so concurrent read-only status never sees a partial receipt.
func packageWrite(dir *os.File, name string, value any, mode uint32) error {
	var suffix [16]byte
	if _, err := rand.Read(suffix[:]); err != nil {
		return err
	}
	temp := ".package-state-" + hex.EncodeToString(suffix[:])
	fd, err := syscall.Openat(int(dir.Fd()), temp, syscall.O_WRONLY|syscall.O_NOFOLLOW|syscall.O_CREAT|syscall.O_EXCL|syscall.O_CLOEXEC, mode)
	if err != nil {
		return err
	}
	defer unlinkAt(dir, temp)
	f := os.NewFile(uintptr(fd), temp)
	err = json.NewEncoder(f).Encode(value)
	if err == nil {
		err = f.Sync()
	}
	err = errors.Join(err, f.Close())
	if err != nil {
		return err
	}
	if err = syscall.Renameat(int(dir.Fd()), temp, int(dir.Fd()), name); err != nil {
		return err
	}
	return dir.Sync()
}
func readPackageRequest(dir *os.File, name string) (hostpackages.Request, error) {
	var r hostpackages.Request
	if err := readPackageJSON(dir, name, &r, 64*1024); err != nil {
		return r, err
	}
	return r, r.Validate()
}
func readPackageResult(dir *os.File, id string) (hostpackages.Result, error) {
	var result hostpackages.Result
	if !hostpackages.ValidID(id) {
		return result, errors.New("invalid package job")
	}
	f, err := readAt(dir, packageResultName(id))
	if err != nil {
		return result, err
	}
	defer f.Close()
	d := json.NewDecoder(f)
	d.DisallowUnknownFields()
	err = d.Decode(&result)
	if err == nil && d.Decode(&struct{}{}) != io.EOF {
		err = errors.New("invalid package state")
	}
	if err == nil && result.JobID != id {
		return result, errors.New("invalid job identity")
	}
	return result, err
}

func StagePackage(path string, r hostpackages.Request) error {
	if err := r.Validate(); err != nil {
		return err
	}
	dir, err := openDrop(path)
	if err != nil {
		return err
	}
	defer dir.Close()
	// A long package job owns this same handoff lock. An identical submission is
	// safe to acknowledge using read-only job state, not queue again.
	if err = syscall.Flock(int(dir.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		if prev, e := readPackageResult(dir, r.JobID); e == nil {
			if prev.RequestDigest == r.Digest() {
				return nil
			}
			return errors.New("job id already used")
		}
		if active, e := readPackageRequest(dir, packageActiveName); e == nil && reflect.DeepEqual(active, r) {
			return nil
		}
		return errors.New("host job active")
	}
	defer syscall.Flock(int(dir.Fd()), syscall.LOCK_UN)
	if prev, err := readPackageResult(dir, r.JobID); err == nil {
		if prev.RequestDigest == r.Digest() {
			return nil
		}
		return errors.New("job id already used")
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	for _, name := range []string{packageRequestName, packageActiveName} {
		if prev, e := readPackageRequest(dir, name); e == nil {
			if reflect.DeepEqual(prev, r) {
				return nil
			}
			return errors.New("host package job active")
		} else if !errors.Is(e, os.ErrNotExist) {
			return e
		}
	}
	if !noExisting(path) {
		return errors.New("agent update active")
	}
	return packageWrite(dir, packageRequestName, r, 0600)
}

func PackageStatus(path, id string) (hostpackages.Result, error) {
	var result hostpackages.Result
	if !hostpackages.ValidID(id) {
		return result, errors.New("invalid package job")
	}
	dir, err := openDrop(path)
	if err != nil {
		return result, err
	}
	defer dir.Close()
	if result, err = readPackageResult(dir, id); err == nil {
		return result, nil
	} else if !errors.Is(err, os.ErrNotExist) {
		return result, err
	}
	for _, s := range []struct{ name, status string }{{packageActiveName, "running"}, {packageRequestName, "queued"}} {
		if req, e := readPackageRequest(dir, s.name); e == nil && req.JobID == id {
			return hostpackages.NewResult(req, "", s.status), nil
		}
	}
	return result, errors.New("unknown package job")
}

type packageExecutor func(context.Context, hostpackages.Request) hostpackages.Result

// WorkPackage consumes one staged request at most once. If a prior worker
// died after the durable claim, report unconfirmed instead of replaying it.
func WorkPackage(ctx context.Context, path string, execute packageExecutor) error {
	dir, err := openDrop(path)
	if err != nil {
		return err
	}
	defer dir.Close()
	if err = syscall.Flock(int(dir.Fd()), syscall.LOCK_EX); err != nil {
		return err
	}
	defer syscall.Flock(int(dir.Fd()), syscall.LOCK_UN)
	if active, e := readPackageRequest(dir, packageActiveName); e == nil {
		if _, e = readPackageResult(dir, active.JobID); errors.Is(e, os.ErrNotExist) {
			result := hostpackages.NewResult(active, "", "unconfirmed")
			if e = packageWrite(dir, packageResultName(active.JobID), result, 0644); e != nil {
				return e
			}
		} else if e != nil {
			return e
		}
		if pending, e := readPackageRequest(dir, packageRequestName); e == nil && pending.JobID == active.JobID {
			_ = unlinkAt(dir, packageRequestName)
		}
		if e = unlinkAt(dir, packageActiveName); e != nil {
			return e
		}
		return dir.Sync()
	} else if !errors.Is(e, os.ErrNotExist) {
		return e
	}
	req, err := readPackageRequest(dir, packageRequestName)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("invalid staged package request: %w", err)
	}
	if _, err = readPackageResult(dir, req.JobID); err == nil {
		return unlinkAt(dir, packageRequestName)
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if err = packageWrite(dir, packageActiveName, req, 0644); err != nil {
		return err
	}
	// Commit the claim before removing the request, then before running package
	// manager commands. A restart can never infer success from the claim.
	if err = dir.Sync(); err != nil {
		return err
	}
	if err = unlinkAt(dir, packageRequestName); err != nil {
		return err
	}
	if err = dir.Sync(); err != nil {
		return err
	}
	result := execute(ctx, req)
	if result.JobID != req.JobID || result.RequestDigest != req.Digest() {
		return errors.New("invalid package job result")
	}
	if err = packageWrite(dir, packageResultName(req.JobID), result, 0644); err != nil {
		return err
	}
	if err = dir.Sync(); err != nil {
		return err
	}
	if err = unlinkAt(dir, packageActiveName); err != nil {
		return err
	}
	return dir.Sync()
}
