package computer

import (
	"context"
	"errors"
	"testing"

	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

const revisionState = `{"status":"ok","control":{"owner":"none"},"display":{"width":1280,"height":720,"orientation":"landscape","revision":4}}`

func TestCoordinateInputSendsRememberedRevision(t *testing.T) {
	backend := &fakeVirDes{
		png:          []byte("\x89PNG\r\n\x1a\nimg"),
		controlState: []byte(revisionState),
	}
	service := NewService(backend, "test-agent")
	ctx := context.Background()

	if _, err := service.Execute(ctx, Input{Action: "screenshot"}); err != nil {
		t.Fatal(err)
	}
	if _, err := service.Execute(ctx, Input{Action: "left_click", Coordinate: []int{10, 10}}); err != nil {
		t.Fatal(err)
	}
	if _, err := service.Execute(ctx, Input{Action: "left_click", Ref: "s1e1"}); err != nil {
		t.Fatal(err)
	}
	if _, err := service.Execute(ctx, Input{Action: "key", Key: "Tab"}); err != nil {
		t.Fatal(err)
	}

	want := []int{4, -1, -1}
	if len(backend.inputRevisions) != len(want) {
		t.Fatalf("inputRevisions = %v, want %v", backend.inputRevisions, want)
	}
	for index := range want {
		if backend.inputRevisions[index] != want[index] {
			t.Fatalf("inputRevisions = %v, want %v", backend.inputRevisions, want)
		}
	}
}

func TestCoordinateInputSendsNoRevisionBeforeAnythingSeen(t *testing.T) {
	backend := &fakeVirDes{controlState: []byte(revisionState)}
	service := NewService(backend, "test-agent")

	if _, err := service.Execute(context.Background(), Input{Action: "left_click", Coordinate: []int{10, 10}}); err != nil {
		t.Fatal(err)
	}
	if len(backend.inputRevisions) != 1 || backend.inputRevisions[0] != -1 {
		t.Fatalf("inputRevisions = %v, want [-1]", backend.inputRevisions)
	}
}

func TestDesktopInfoRemembersRevision(t *testing.T) {
	backend := &fakeVirDes{controlState: []byte(revisionState)}
	service := NewService(backend, "test-agent")
	ctx := context.Background()

	if _, err := service.DesktopInfo(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := service.Execute(ctx, Input{Action: "left_click", Coordinate: []int{10, 10}}); err != nil {
		t.Fatal(err)
	}
	if len(backend.inputRevisions) != 1 || backend.inputRevisions[0] != 4 {
		t.Fatalf("inputRevisions = %v, want [4]", backend.inputRevisions)
	}
}

func TestBatchCoordinateStepSendsRememberedRevision(t *testing.T) {
	backend := &batchBackend{fakeVirDes: fakeVirDes{
		png:          []byte("png"),
		controlState: []byte(revisionState),
	}}
	service := NewService(backend, "agent")
	ctx := context.Background()
	settle := 0

	if _, err := service.Execute(ctx, Input{Action: "screenshot"}); err != nil {
		t.Fatal(err)
	}
	if _, err := service.Execute(ctx, Input{Actions: []Input{
		{Action: "left_click", Coordinate: []int{5, 5}},
		pressTab,
	}, SettleMS: &settle}); err != nil {
		t.Fatal(err)
	}

	// The click claims under Apply, the key continues; only the coordinate
	// step carries the revision.
	want := []int{4, -1}
	if len(backend.inputRevisions) != len(want) {
		t.Fatalf("inputRevisions = %v, want %v", backend.inputRevisions, want)
	}
	for index := range want {
		if backend.inputRevisions[index] != want[index] {
			t.Fatalf("inputRevisions = %v, want %v", backend.inputRevisions, want)
		}
	}
}

func TestSetOrientationPostsAndReturnsScreenshot(t *testing.T) {
	backend := &fakeVirDes{png: []byte("\x89PNG\r\n\x1a\nimg")}
	service := NewService(backend, "test-agent")
	ctx := context.Background()

	result, err := service.Execute(ctx, Input{Action: "set_orientation", Orientation: "portrait"})
	if err != nil {
		t.Fatal(err)
	}
	if len(backend.displayCalls) != 1 || backend.displayCalls[0] != "portrait:test-agent" {
		t.Fatalf("displayCalls = %v, want [portrait:test-agent]", backend.displayCalls)
	}
	want := "The screen is now 720x1280 (portrait). Coordinates from before are no longer valid."
	if result.Text != want {
		t.Fatalf("text = %q, want %q", result.Text, want)
	}
	if string(result.Image) != "\x89PNG\r\n\x1a\nimg" || result.MIMEType != "image/png" {
		t.Fatalf("result image = %q %q, want the screenshot", result.Image, result.MIMEType)
	}

	// The turn's revision is what the next coordinate input reports.
	if _, err := service.Execute(ctx, Input{Action: "left_click", Coordinate: []int{3, 3}}); err != nil {
		t.Fatal(err)
	}
	if len(backend.inputRevisions) != 1 || backend.inputRevisions[0] != 9 {
		t.Fatalf("inputRevisions = %v, want [9]", backend.inputRevisions)
	}
}

func TestSetOrientationRejectsUnknownOrientation(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	for _, orientation := range []string{"", "sideways", "PORTRAIT"} {
		if _, err := service.Execute(context.Background(), Input{Action: "set_orientation", Orientation: orientation}); err == nil {
			t.Fatalf("orientation %q: want an error", orientation)
		}
	}
	if len(backend.displayCalls) != 0 {
		t.Fatalf("displayCalls = %v, want none", backend.displayCalls)
	}
}

func TestSetOrientationSurfacesAPIError(t *testing.T) {
	backend := &fakeVirDes{displayErr: &virdes.APIError{Status: 409, Code: "RECORDING_ACTIVE", Message: "a recording runs"}}
	service := NewService(backend, "test-agent")

	_, err := service.Execute(context.Background(), Input{Action: "set_orientation", Orientation: "landscape"})
	var apiErr *virdes.APIError
	if err == nil || !errors.As(err, &apiErr) || apiErr.Code != "RECORDING_ACTIVE" {
		t.Fatalf("err = %v, want the API conflict", err)
	}
}
