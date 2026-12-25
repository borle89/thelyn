package observation

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"sync"
	"time"
)

const (
	DefaultCapacity = 512
	maxSpoolBytes   = 1 << 20
)

var (
	identifier = regexp.MustCompile(`^[a-f0-9]{32}$`)
	unitName   = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.@:-]{0,242}\.service$`)
	stateName  = regexp.MustCompile(`^[a-z][a-z0-9-]{0,31}$`)
)

type Event struct {
	ID         string    `json:"id"`
	WatchID    string    `json:"watch_id"`
	Unit       string    `json:"unit"`
	ObservedAt time.Time `json:"observed_at"`
	State      string    `json:"state"`
}

// Watch records the operator's original deadline and the last durable state.
// The last state is committed atomically with its event, including when the
// event is later acknowledged or discarded from the bounded replay queue.
type Watch struct {
	ID        string    `json:"id"`
	Unit      string    `json:"unit"`
	ExpiresAt time.Time `json:"expires_at"`
	LastState string    `json:"last_state,omitempty"`
}

type persisted struct {
	Discarded uint64           `json:"discarded"`
	Events    []Event          `json:"events"`
	Watches   map[string]Watch `json:"watches,omitempty"`
}

// Spool stores only typed changes, not command output or credentials.
// One host-agent process owns the file and workers share this handle.
type Spool struct {
	mu       sync.Mutex
	path     string
	capacity int
	data     persisted
}

func Open(path string, capacity int) (*Spool, error) {
	if !filepath.IsAbs(path) || capacity < 1 || capacity > DefaultCapacity {
		return nil, errors.New("invalid observation spool settings")
	}
	s := &Spool{path: path, capacity: capacity}
	f, err := os.Open(path)
	if errors.Is(err, os.ErrNotExist) {
		return s, nil
	}
	if err != nil {
		return nil, err
	}
	defer f.Close()
	raw, err := io.ReadAll(io.LimitReader(f, maxSpoolBytes+1))
	if err != nil {
		return nil, err
	}
	if len(raw) > maxSpoolBytes {
		return nil, errors.New("observation spool exceeds bounded format")
	}
	if err := json.Unmarshal(raw, &s.data); err != nil {
		return nil, fmt.Errorf("read observation spool: %w", err)
	}
	ids := make(map[string]bool, len(s.data.Events))
	for _, e := range s.data.Events {
		if !e.valid() || ids[e.ID] {
			return nil, errors.New("invalid event in observation spool")
		}
		ids[e.ID] = true
	}
	if len(s.data.Watches) > DefaultCapacity {
		return nil, errors.New("observation watch store exceeds bounded format")
	}
	for id, w := range s.data.Watches {
		if id != w.ID || !ValidID(w.ID) || !ValidUnit(w.Unit) || w.ExpiresAt.IsZero() ||
			(w.LastState != "" && !stateName.MatchString(w.LastState)) {
			return nil, errors.New("invalid observation watch in spool")
		}
	}
	if len(s.data.Events) > capacity {
		next := s.data
		next.prune(capacity)
		if err := s.commit(next); err != nil {
			return nil, err
		}
	}
	return s, nil
}

func ValidUnit(unit string) bool { return unitName.MatchString(unit) }
func ValidID(id string) bool     { return identifier.MatchString(id) }

func (e Event) valid() bool {
	return ValidID(e.ID) && ValidID(e.WatchID) && ValidUnit(e.Unit) &&
		!e.ObservedAt.IsZero() && stateName.MatchString(e.State)
}

// ActiveWatches removes expired definitions without touching pending events.
func (s *Spool) ActiveWatches(now time.Time) ([]Watch, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	next := s.data
	next.Watches = maps.Clone(s.data.Watches)
	watches := make([]Watch, 0, len(next.Watches))
	for id, w := range next.Watches {
		if !now.Before(w.ExpiresAt) {
			delete(next.Watches, id)
		} else {
			watches = append(watches, w)
		}
	}
	if len(next.Watches) != len(s.data.Watches) {
		if err := s.commit(next); err != nil {
			return nil, err
		}
	}
	return watches, nil
}

// BeginWatch persists the exact definition before returning acceptance. Duplicate
// starts do not extend the deadline or change the unit of an active watch.
func (s *Spool) BeginWatch(id, unit string, now time.Time, duration time.Duration) (Watch, error) {
	if !ValidID(id) || !ValidUnit(unit) || duration < time.Second || duration > 24*time.Hour {
		return Watch{}, errors.New("invalid manual observation")
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if w, ok := s.data.Watches[id]; ok {
		if unit != w.Unit || !now.Before(w.ExpiresAt) {
			return Watch{}, errors.New("observation definition no longer active")
		}
		return w, nil
	}
	next := s.data
	next.Watches = maps.Clone(s.data.Watches)
	if next.Watches == nil {
		next.Watches = make(map[string]Watch)
	}
	for key, w := range next.Watches {
		if !now.Before(w.ExpiresAt) {
			delete(next.Watches, key)
		}
	}
	if len(next.Watches) >= DefaultCapacity {
		return Watch{}, errors.New("observation watch store full")
	}
	w := Watch{ID: id, Unit: unit, ExpiresAt: now.Add(duration).UTC()}
	next.Watches[id] = w
	if err := s.commit(next); err != nil {
		return Watch{}, err
	}
	return w, nil
}

// RecordWatch writes a real state transition and its new last state together.
// Repeated sampling after a process restart therefore does not duplicate it.
func (s *Spool) RecordWatch(id, state string, observed time.Time) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	w, ok := s.data.Watches[id]
	if !ok || !observed.Before(w.ExpiresAt) || observed.IsZero() || !stateName.MatchString(state) {
		return false, errors.New("observation watch no longer active or invalid state")
	}
	if state == w.LastState {
		return false, nil
	}
	var random [16]byte
	if _, err := rand.Read(random[:]); err != nil {
		return false, err
	}
	e := Event{ID: hex.EncodeToString(random[:]), WatchID: id, Unit: w.Unit, State: state, ObservedAt: observed.UTC()}
	next := s.data
	next.Events = append(slices.Clone(s.data.Events), e)
	next.prune(s.capacity)
	next.Watches = maps.Clone(s.data.Watches)
	w.LastState = state
	next.Watches[id] = w
	if err := s.commit(next); err != nil {
		return false, err
	}
	return true, nil
}

// Append assigns a stable ID before an event becomes eligible for transport.
func (s *Spool) Append(watch, unit, state string, observed time.Time) (Event, error) {
	var random [16]byte
	if _, err := rand.Read(random[:]); err != nil {
		return Event{}, err
	}
	e := Event{ID: hex.EncodeToString(random[:]), WatchID: watch, Unit: unit, State: state, ObservedAt: observed.UTC()}
	if !e.valid() {
		return Event{}, errors.New("invalid observation event")
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	next := s.data
	next.Events = append(slices.Clone(s.data.Events), e)
	next.prune(s.capacity)
	if err := s.commit(next); err != nil {
		return Event{}, err
	}
	return e, nil
}

func (p *persisted) prune(capacity int) {
	if excess := len(p.Events) - capacity; excess > 0 {
		p.Discarded += uint64(excess)
		p.Events = slices.Clone(p.Events[excess:])
	}
}

func (s *Spool) Pending(limit int) ([]Event, uint64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	n := max(0, min(limit, len(s.data.Events)))
	return slices.Clone(s.data.Events[:n]), s.data.Discarded
}

// Ack removes only explicitly acknowledged IDs, so a failed exchange is replayable.
func (s *Spool) Ack(ids []string) error {
	found := make(map[string]bool, len(ids))
	for _, id := range ids {
		if !ValidID(id) {
			return errors.New("invalid observation acknowledgement")
		}
		found[id] = true
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	next := s.data
	next.Events = make([]Event, 0, len(s.data.Events))
	for _, e := range s.data.Events {
		if !found[e.ID] {
			next.Events = append(next.Events, e)
		}
	}
	if len(next.Events) == len(s.data.Events) {
		return nil
	}
	return s.commit(next)
}

// Caller holds mu unless initializing an unshared spool.
func (s *Spool) commit(next persisted) error {
	dir := filepath.Dir(s.path)
	f, err := os.CreateTemp(dir, ".observations-")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if err := json.NewEncoder(f).Encode(next); err != nil {
		f.Close()
		return err
	}
	if err := f.Sync(); err != nil {
		f.Close()
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	if err := os.Rename(f.Name(), s.path); err != nil {
		return err
	}
	s.data = next
	// Persist the rename as well as file contents on the supported Linux hosts.
	parent, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer parent.Close()
	return parent.Sync()
}
