package launcher

import (
	"context"
	"strings"
	"testing"
)

// Case 33: a missing local image without a registry path explains the fix.
func TestPrepareImageLocalMissing(t *testing.T) {
	cluster := newFakeCluster(t)
	cluster.imageMissing = true
	docker := &Docker{command: []string{"/usr/bin/docker"}, run: cluster.run}

	err := docker.prepareImage(context.Background(), "virdes:local", func(string) {})
	if err == nil || !strings.Contains(err.Error(), "docker compose build") {
		t.Fatalf("err = %v, want it to mention docker compose build", err)
	}
}

// Case 34: pull progress counts the parts that are ready, across split lines.
func TestPullProgressCountsParts(t *testing.T) {
	var reports []string
	progress := &pullProgress{
		report: func(line string) { reports = append(reports, line) },
		layers: map[string]bool{},
	}
	// A line split in the middle must still count once it is whole.
	for _, chunk := range []string{
		"aaaaaa: Pulling fs layer\nbbbbbb: Pull",
		"ing fs layer\ncccccc: Pulling fs layer\n",
		"aaaaaa: Pull complete\n",
	} {
		if _, err := progress.Write([]byte(chunk)); err != nil {
			t.Fatal(err)
		}
	}
	if len(reports) == 0 {
		t.Fatal("no progress was reported")
	}
	last := reports[len(reports)-1]
	if !strings.Contains(last, "1 of 3 parts are ready") {
		t.Fatalf("last report = %q, want 1 of 3 parts are ready", last)
	}
}
