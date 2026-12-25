package agentupdate

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
)

// Additional handoff file, not a change to the strictly decoded legacy request.
const updateJobName = "update-receipt-job.json"

type updateReceiptRef struct {
	JobID          string `json:"job_id"`
	Version        string `json:"version"`
	SHA256         string `json:"sha256"`
	Switched       bool   `json:"switched"`
	PreviousSHA256 string `json:"previous_sha256,omitempty"`
}

type UpdateReceipt struct {
	JobID          string `json:"job_id"`
	Version        string `json:"version"`
	SHA256         string `json:"sha256"`
	Status         string `json:"status"`
	PreviousSHA256 string `json:"previous_sha256,omitempty"`
}

func validReceiptRef(ref updateReceiptRef) bool {
	return ValidUninstallID(ref.JobID) && validRef(Request{Version: ref.Version, SHA256: ref.SHA256}) &&
		(ref.PreviousSHA256 == "" || digestPattern.MatchString(ref.PreviousSHA256))
}

func receiptMatches(ref updateReceiptRef, req Request) bool {
	return validReceiptRef(ref) && ref.Version == req.Version && ref.SHA256 == req.SHA256
}

func updateResultName(job string) string { return "update-result-" + job + ".json" }

func binaryDigest(name string) string {
	f, err := os.Open(name)
	if err != nil {
		return ""
	}
	defer f.Close()
	h := sha256.New()
	n, err := io.Copy(h, io.LimitReader(f, maxBinary+1))
	if err != nil || n == 0 || n > maxBinary {
		return ""
	}
	return hex.EncodeToString(h.Sum(nil))
}

func readUpdateRef(dir *os.File) (updateReceiptRef, error) {
	var ref updateReceiptRef
	err := readPackageJSON(dir, updateJobName, &ref, 8192)
	if err != nil || !validReceiptRef(ref) {
		return ref, errors.New("no valid update receipt reference")
	}
	return ref, nil
}

func publishUpdateReceipt(dir *os.File, ref updateReceiptRef, status string) {
	if !validReceiptRef(ref) {
		return
	}
	// Root worker serializes receipt writes under the existing handoff lock.
	// Once a terminal receipt exists, no later recovery attempt rewrites it.
	var existing UpdateReceipt
	if err := readPackageJSON(dir, updateResultName(ref.JobID), &existing, 8192); err == nil {
		return
	} else if !errors.Is(err, os.ErrNotExist) {
		return
	}
	value := UpdateReceipt{JobID: ref.JobID, Version: ref.Version, SHA256: ref.SHA256,
		Status: status, PreviousSHA256: ref.PreviousSHA256}
	// Notification evidence is best-effort; do not make it an update gate.
	_ = packageWrite(dir, updateResultName(ref.JobID), value, 0644)
}

// ReadUpdateReceipt returns the native worker's exact terminal observation.
// A successful restore/update additionally verifies the currently executing
// binary bytes. No result or an unmatched later executable remains unconfirmed.
func ReadUpdateReceipt(path, executable, job string) (UpdateReceipt, error) {
	var receipt UpdateReceipt
	if !ValidUninstallID(job) {
		return receipt, errors.New("invalid update job")
	}
	dir, err := openDrop(path)
	if err != nil {
		return receipt, err
	}
	defer dir.Close()
	if err = readPackageJSON(dir, updateResultName(job), &receipt, 8192); err != nil {
		return receipt, err
	}
	if receipt.JobID != job || !validRef(Request{Version: receipt.Version, SHA256: receipt.SHA256}) {
		return receipt, errors.New("invalid update receipt")
	}
	switch receipt.Status {
	case "rolled_back":
		if !digestPattern.MatchString(receipt.PreviousSHA256) || binaryDigest(executable) != receipt.PreviousSHA256 {
			return receipt, errors.New("prior executable not confirmed")
		}
	case "succeeded":
		if binaryDigest(executable) != receipt.SHA256 {
			return receipt, errors.New("replacement executable not confirmed")
		}
	case "rollback_failed", "failed_before_switch":
	default:
		return receipt, errors.New("invalid update receipt outcome")
	}
	return receipt, nil
}

// Preserve evidence from the existing supervisor recovery path, without
// interpreting a stale pre-switch hardlink as a switched transaction.
func recoverWithReceipt(dir *os.File, i Installer) error {
	ref, refErr := readUpdateRef(dir)
	active, activeErr := decodeAt(dir, activeName)
	previous := binaryDigest(i.Binary + ".previous")
	if refErr != nil || activeErr != nil || !receiptMatches(ref, active) || previous == "" {
		return i.Recover()
	}
	switched := ref.Switched || binaryDigest(i.Binary) == ref.SHA256
	if ref.PreviousSHA256 == "" {
		ref.PreviousSHA256 = previous
	}
	err := i.Recover()
	if switched {
		if err != nil {
			publishUpdateReceipt(dir, ref, "rollback_failed")
		} else if ref.PreviousSHA256 == previous && binaryDigest(i.Binary) == previous {
			publishUpdateReceipt(dir, ref, "rolled_back")
		}
	}
	return err
}
