package agentupdate

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
)

const inventoryName = "owned-files.json"
const inventoryJournal = ".owned-files.rollback.json"
const inventoryLimit = 8192

type ownedFile struct {
	Path   string `json:"path"`
	SHA256 string `json:"sha256"`
}

type ownedInventory struct {
	SchemaVersion int         `json:"schema_version"`
	Version       string      `json:"version"`
	Platform      string      `json:"platform"`
	Files         []ownedFile `json:"files"`
}

type savedInventory struct {
	Exists   bool   `json:"exists"`
	Previous []byte `json:"previous,omitempty"`
}

// MatchesOwnedInventory limits v1 to the executable explicitly managed by
// this updater and verifies the selected release and native platform.
func MatchesOwnedInventory(raw []byte, version, platform, digest string) bool {
	want, err := ownedRecord(version, platform, digest)
	if err != nil {
		return false
	}
	var got ownedInventory
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&got) != nil || decoder.Decode(&struct{}{}) != io.EOF || len(got.Files) != 1 {
		return false
	}
	return got.SchemaVersion == want.SchemaVersion && got.Platform == want.Platform &&
		got.Version == want.Version && got.Files[0] == want.Files[0]
}

func ownedRecord(version, platform, digest string) (ownedInventory, error) {
	if !validRef(Request{Version: version, SHA256: digest}) || (platform != "linux-amd64" && platform != "linux-arm64") {
		return ownedInventory{}, errors.New("invalid installed agent reference")
	}
	return ownedInventory{1, version, platform, []ownedFile{{"rootine-host-agent", digest}}}, nil
}

func readBounded(path string) ([]byte, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New("expected regular inventory")
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, inventoryLimit+1))
	if len(data) > inventoryLimit {
		return nil, errors.New("agent inventory exceeds bound")
	}
	return data, err
}

func jsonAtomic(path string, value any) error {
	data, err := json.Marshal(value)
	if err != nil {
		return err
	}
	return bytesAtomic(path, append(data, '\n'))
}

func bytesAtomic(path string, data []byte) error {
	tmp, err := os.CreateTemp(filepath.Dir(path), ".agent-inventory-")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	defer tmp.Close()
	if _, err = tmp.Write(data); err != nil {
		return err
	}
	if err = tmp.Chmod(0644); err != nil {
		return err
	}
	if err = tmp.Sync(); err != nil {
		return err
	}
	if err = tmp.Close(); err != nil {
		return err
	}
	if err = os.Rename(tmp.Name(), path); err != nil {
		return err
	}
	return syncParent(path)
}

func ignoreMissing(err error) error {
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	return err
}

func (i Installer) invPath(name string) string {
	return filepath.Join(filepath.Dir(i.Binary), name)
}

func (i Installer) saveInventory() error {
	if i.OwnedPlatform == "" {
		return nil
	}
	previous, err := readBounded(i.invPath(inventoryName))
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return jsonAtomic(i.invPath(inventoryJournal), savedInventory{err == nil, previous})
}

func (i Installer) commitInventory(req Request) error {
	if i.OwnedPlatform == "" {
		return nil
	}
	value, err := ownedRecord(req.Version, i.OwnedPlatform, req.SHA256)
	if err != nil {
		return err
	}
	return jsonAtomic(i.invPath(inventoryName), value)
}

func (i Installer) restoreInventory() error {
	if i.OwnedPlatform == "" {
		return nil
	}
	old, err := readBounded(i.invPath(inventoryJournal))
	if errors.Is(err, os.ErrNotExist) {
		return nil // Previous transaction from a build predating inventory.
	}
	if err != nil {
		return err
	}
	var saved savedInventory
	if err = json.NewDecoder(bytes.NewReader(old)).Decode(&saved); err != nil {
		return err
	}
	if saved.Exists {
		return bytesAtomic(i.invPath(inventoryName), saved.Previous)
	}
	err = ignoreMissing(os.Remove(i.invPath(inventoryName)))
	if err == nil {
		err = syncParent(i.invPath(inventoryName))
	}
	return err
}

func (i Installer) clearInventoryJournal() error {
	if i.OwnedPlatform == "" {
		return nil
	}
	return ignoreMissing(os.Remove(i.invPath(inventoryJournal)))
}
