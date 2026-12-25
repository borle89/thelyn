package observation

import (
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestSpoolReplaysAcrossRestartAndOnlyClearsAcknowledged(t *testing.T) {
	path := filepath.Join(t.TempDir(), "events.json")
	s, err := Open(path, 3)
	if err != nil {
		t.Fatal(err)
	}
	t0 := time.Date(2026, 12, 21, 12, 40, 0, 0, time.UTC)
	watch := strings.Repeat("a", 32)
	e, err := s.Append(watch, "pihole-FTL.service", "failed", t0)
	if err != nil {
		t.Fatal(err)
	}
	good, err := s.Append(watch, "pihole-FTL.service", "active", t0.Add(8*time.Second))
	if err != nil {
		t.Fatal(err)
	}
	restarted, err := Open(path, 3)
	if err != nil {
		t.Fatal(err)
	}
	for _, q := range []*Spool{s, restarted} {
		got, lost := q.Pending(2)
		if len(got) != 2 || got[0] != e || got[1] != good || lost != 0 {
			t.Fatalf("replay = %#v, %d", got, lost)
		}
	}
	if err := restarted.Ack([]string{e.ID}); err != nil {
		t.Fatal(err)
	}
	if err := restarted.Ack([]string{e.ID}); err != nil {
		t.Fatal(err)
	}
	restarted, err = Open(path, 3)
	if err != nil {
		t.Fatal(err)
	}
	got, _ := restarted.Pending(2)
	if len(got) != 1 || got[0] != good {
		t.Fatalf("pending = %#v", got)
	}
}

func TestSpoolBoundedLossAndValidation(t *testing.T) {
	path := filepath.Join(t.TempDir(), "events.json")
	s, err := Open(path, 2)
	if err != nil {
		t.Fatal(err)
	}
	watch := strings.Repeat("b", 32)
	for _, state := range []string{"active", "failed", "active"} {
		if _, err := s.Append(watch, "dbus.service", state, time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := s.Append(watch, "--help.service", "active", time.Now()); err == nil {
		t.Fatal("invalid unit accepted")
	}
	got, lost := s.Pending(4)
	if len(got) != 2 || lost != 1 || got[0].State != "failed" {
		t.Fatalf("pending = %#v; discarded = %d", got, lost)
	}
	s, err = Open(path, 1)
	if err != nil {
		t.Fatal(err)
	}
	got, lost = s.Pending(4)
	if len(got) != 1 || lost != 2 || got[0].State != "active" {
		t.Fatalf("reduced capacity = %#v; discarded = %d", got, lost)
	}
}
