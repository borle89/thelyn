package main

import (
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"slices"
	"sync"
	"time"

	"rootine/hostagent/internal/observation"
)

type observationManager struct {
	ctx     context.Context
	spool   *observation.Spool
	mu      sync.Mutex
	running map[string]time.Time
}

func openObservations(ctx context.Context, identityPath string) (*observationManager, error) {
	path, err := filepath.Abs(identityPath + ".observations.json")
	if err != nil {
		return nil, err
	}
	spool, err := observation.Open(path, observation.DefaultCapacity)
	if err != nil {
		return nil, err
	}
	watches, err := spool.ActiveWatches(time.Now())
	if err != nil {
		return nil, err
	}
	m := &observationManager{ctx: ctx, spool: spool, running: map[string]time.Time{}}
	m.mu.Lock()
	for _, w := range watches {
		m.runWatchLocked(w)
	}
	m.mu.Unlock()
	return m, nil
}

func (m *observationManager) startObservation(args map[string]json.RawMessage) (map[string]any, error) {
	if m == nil {
		return nil, errors.New("local observations unavailable")
	}
	var id, unit string
	var duration int
	if len(args) != 3 || json.Unmarshal(args["watch_id"], &id) != nil ||
		json.Unmarshal(args["unit"], &unit) != nil || json.Unmarshal(args["duration_seconds"], &duration) != nil ||
		!observation.ValidID(id) || !observation.ValidUnit(unit) || duration < 1 || duration > 86400 {
		return nil, errors.New("invalid manual observation")
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	w, err := m.spool.BeginWatch(id, unit, time.Now(), time.Duration(duration)*time.Second)
	if err != nil {
		return nil, err
	}
	m.runWatchLocked(w)
	return map[string]any{"watch_id": id, "unit": unit, "expires_at": w.ExpiresAt.UTC().Format(time.RFC3339)}, nil
}

// Caller holds m.mu.
func (m *observationManager) runWatchLocked(w observation.Watch) {
	if _, exists := m.running[w.ID]; exists || !time.Now().Before(w.ExpiresAt) {
		return
	}
	m.running[w.ID] = w.ExpiresAt
	watch, stop := context.WithDeadline(m.ctx, w.ExpiresAt)
	go func() {
		defer stop()
		defer func() { m.mu.Lock(); delete(m.running, w.ID); m.mu.Unlock() }()
		m.capture(watch, w.ID, w.Unit)
	}()
}

func (m *observationManager) capture(ctx context.Context, id, unit string) {
	args := map[string]json.RawMessage{"unit": nil}
	args["unit"], _ = json.Marshal(unit)
	t := time.NewTicker(5 * time.Second)
	defer t.Stop()
	for ctx.Err() == nil {
		status, err := readServiceStatus(ctx, args)
		if ctx.Err() != nil {
			return
		}
		next := "unknown"
		if err == nil {
			if active, ok := status["ActiveState"].(string); ok {
				next = active
			}
		}
		// RecordWatch compares with durable last state and enforces the original
		// deadline atomically with the event, even after restart.
		_, _ = m.spool.RecordWatch(id, next, time.Now())

		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

type observationAck struct {
	Type string   `json:"type"`
	IDs  []string `json:"ids"`
}

func pumpObservations(ctx context.Context, s *observation.Spool, acks <-chan []string, send func(any) error) error {
	t := time.NewTicker(time.Second)
	defer t.Stop()
	for {
		events, discarded := s.Pending(16)
		if len(events) > 0 {
			if err := send(map[string]any{"type": "observation_events", "events": events, "discarded": discarded}); err != nil {
				return err
			}
			want := make([]string, len(events))
			for i, e := range events {
				want[i] = e.ID
			}
			timer := time.NewTimer(15 * time.Second)
			select {
			case <-ctx.Done():
				timer.Stop()
				return ctx.Err()
			case <-timer.C:
				return errors.New("observation acknowledgement timed out")
			case ids := <-acks:
				timer.Stop()
				if !slices.Equal(ids, want) {
					return errors.New("invalid observation acknowledgement")
				}
				if err := s.Ack(ids); err != nil {
					return err
				}
			}
			continue
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-t.C:
		}
	}
}
