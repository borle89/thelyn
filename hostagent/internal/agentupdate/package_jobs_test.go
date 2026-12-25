package agentupdate

import (
	"context"
	"os"
	"rootine/hostagent/internal/hostpackages"
	"testing"
)

func testPackageRequest() hostpackages.Request {
	return hostpackages.Request{JobID: "0123456789abcdef0123456789abcdef", Action: "apply", Packages: []string{"fixture"}}
}

func TestPackageDurableLifecycle(t *testing.T) {
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	r := testPackageRequest()
	if err := StagePackage(dir, r); err != nil {
		t.Fatal(err)
	}
	if err := StagePackage(dir, r); err != nil {
		t.Fatal("idempotent stage", err)
	}
	wrong := r
	wrong.Packages = []string{"different"}
	if err := StagePackage(dir, wrong); err == nil {
		t.Fatal("changed request accepted")
	}
	if res, e := PackageStatus(dir, r.JobID); e != nil || res.Status != "queued" {
		t.Fatal(res, e)
	}
	if err := StageUninstall(dir, "abcdef0123456789abcdef0123456789"); err == nil {
		t.Fatal("uninstall admitted while queued")
	}
	count := 0
	run := func(_ context.Context, req hostpackages.Request) hostpackages.Result {
		count++
		if res, e := PackageStatus(dir, r.JobID); e != nil || res.Status != "running" {
			t.Fatal(res, e)
		}
		if err := StagePackage(dir, r); err != nil {
			t.Fatal("running retry", err)
		}
		return hostpackages.NewResult(req, "apt", "applied")
	}
	if err := WorkPackage(context.Background(), dir, run); err != nil {
		t.Fatal(err)
	}
	if err := WorkPackage(context.Background(), dir, run); err != nil {
		t.Fatal(err)
	}
	if err := StagePackage(dir, r); err != nil {
		t.Fatal(err)
	}
	if err := StagePackage(dir, wrong); err == nil {
		t.Fatal("changed result id accepted")
	}
	if count != 1 {
		t.Fatal(count)
	}
	if res, e := PackageStatus(dir, r.JobID); e != nil || res.Status != "applied" || res.RequestDigest != r.Digest() {
		t.Fatal(res, e)
	}
}

func TestPackageCrashAfterClaimNeverRepeats(t *testing.T) {
	path := t.TempDir()
	if err := os.Chmod(path, 0700); err != nil {
		t.Fatal(err)
	}
	r := testPackageRequest()
	if err := StagePackage(path, r); err != nil {
		t.Fatal(err)
	}
	dir, err := openDrop(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := packageWrite(dir, packageActiveName, r, 0644); err != nil {
		t.Fatal(err)
	}
	dir.Close()
	run := func(_ context.Context, req hostpackages.Request) hostpackages.Result {
		t.Fatal("interrupted job replayed")
		return hostpackages.NewResult(req, "apt", "applied")
	}
	if err := WorkPackage(context.Background(), path, run); err != nil {
		t.Fatal(err)
	}
	if err := WorkPackage(context.Background(), path, run); err != nil {
		t.Fatal(err)
	}
	if res, e := PackageStatus(path, r.JobID); e != nil || res.Status != "unconfirmed" {
		t.Fatal(res, e)
	}
}
