package hostpackages

import (
	"context"
	"fmt"
	"strings"
	"testing"
)

func TestFullCandidateDiscovery120(t *testing.T) {
	var output strings.Builder
	for i := 0; i < 120; i++ {
		fmt.Fprintf(&output, "pkg%03d/stable 2 amd64 [upgradable from: 1]\n", i)
	}
	report := CheckLimit(context.Background(), "apt", func(context.Context, string, ...string) (string, int) { return output.String(), 0 }, 0)
	rows := report["packages"].([]Candidate)
	if len(rows) != 120 || rows[119].Name != "pkg119" || report["truncated"] != false {
		t.Fatalf("unexpected result: %#v", report)
	}
}
