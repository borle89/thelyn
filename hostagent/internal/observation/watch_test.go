package observation

import (
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestWatchStateSurvivesProcessRestartAndAcknowledgement(t *testing.T) {
	path := filepath.Join(t.TempDir(), "observations.json")
	s, err := Open(path, 3)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now().UTC()
	id := strings.Repeat("c", 32)
	w, err := s.BeginWatch(id, "dbus.service", now, 30*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if changed, err := s.RecordWatch(id, "active", now); err != nil || !changed {
		t.Fatal(changed, err)
	}
	events, _ := s.Pending(3)
	if err := s.Ack([]string{events[0].ID}); err != nil {
		t.Fatal(err)
	}
	if changed, err := s.RecordWatch(id, "failed", now.Add(time.Second)); err != nil || !changed {
		t.Fatal(changed, err)
	}
	before, _ := s.Pending(3)
	s, err = Open(path, 3)
	if err != nil {
		t.Fatal(err)
	}
	resume, err := s.ActiveWatches(now.Add(2 * time.Second))
	if err != nil || len(resume) != 1 || resume[0].LastState != "failed" || !resume[0].ExpiresAt.Equal(w.ExpiresAt) {
		t.Fatal(resume, err)
	}
	again, err := s.BeginWatch(id, "dbus.service", now.Add(2*time.Second), time.Hour)
	if err != nil || !again.ExpiresAt.Equal(w.ExpiresAt) {
		t.Fatal(again, err)
	}
	if _, err := s.BeginWatch(id, "different.service", now.Add(2*time.Second), time.Hour); err == nil {
		t.Fatal("unit changed")
	}
	if changed, err := s.RecordWatch(id, "failed", now.Add(2*time.Second)); err != nil || changed {
		t.Fatal(changed, err)
	}
	if changed, err := s.RecordWatch(id, "inactive", now.Add(3*time.Second)); err != nil || !changed {
		t.Fatal(changed, err)
	}
	got, lost := s.Pending(3)
	if len(got) != 2 || got[0] != before[0] || got[1].State != "inactive" || !got[1].ObservedAt.Equal(now.Add(3*time.Second)) || lost != 0 {
		t.Fatal(got, lost)
	}
	if changed, err := s.RecordWatch(id, "active", w.ExpiresAt); err == nil || changed {
		t.Fatal("recorded after expiry")
	}
	s, err = Open(path, 3)
	if err != nil {
		t.Fatal(err)
	}
	resume, err = s.ActiveWatches(w.ExpiresAt)
	if err != nil || len(resume) != 0 {
		t.Fatal(resume, err)
	}
	after, _ := s.Pending(3)
	if len(after) != 2 || after[0] != got[0] || after[1] != got[1] {
		t.Fatal(after)
	}
}
