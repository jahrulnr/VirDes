package computer

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"strings"
	"testing"
	"time"
	"unicode"

	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

// demoPace has the values of the demo profile in desktop/control/profiles.py.
var demoPace = virdes.Pace{CharacterMS: 110, TextMaxMS: 60_000, TextChunk: 12, SettleMS: 180, MoveSteps: 24, MoveDelayMS: 24}

type fakeVirDes struct {
	pace             virdes.Pace
	actions          []virdes.Action
	batches          [][]virdes.Action
	claims           int
	png              []byte
	pngErr           error
	screenshots      int
	cursor           virdes.CursorPosition
	savePath         string
	saveResponse     []byte
	savedPNG         []byte
	recoveryResp     []byte
	controlState     []byte
	stopResp         []byte
	stopErr          error
	recordStates     [][]byte
	sentText         string
	sentEnter        bool
	openedURL        string
	storageAction    string
	stopKeepPauses   bool
	renderName       string
	renderKeepPauses bool
	renderResp       []byte
	renderErr        error
	renderCalls      int
	observeDocument  []byte
	observeErr       error
	observeCalls     int
	observeWindow    string
	resolveElement   virdes.UIElement
	resolveErr       error
	resolveCalls     int
	resolveRefs      []string
	inputRevisions   []int
	displayCalls     []string
	displayState     virdes.DisplayState
	displayErr       error
}

// recordRevision notes the displayRevision an input call carried, or -1 when
// the call sent none.
func (f *fakeVirDes) recordRevision(ctx context.Context) {
	if revision, ok := virdes.DisplayRevision(ctx); ok {
		f.inputRevisions = append(f.inputRevisions, revision)
		return
	}
	f.inputRevisions = append(f.inputRevisions, -1)
}

func (f *fakeVirDes) Apply(ctx context.Context, _ string, actions []virdes.Action) error {
	f.claims++
	f.recordRevision(ctx)
	f.actions = append(f.actions, actions...)
	f.batches = append(f.batches, append([]virdes.Action(nil), actions...))
	return nil
}
func (f *fakeVirDes) Continue(ctx context.Context, _ string, actions []virdes.Action) error {
	f.recordRevision(ctx)
	f.actions = append(f.actions, actions...)
	f.batches = append(f.batches, append([]virdes.Action(nil), actions...))
	return nil
}
func (f *fakeVirDes) SetDisplay(_ context.Context, orientation, agentID string) (virdes.DisplayState, error) {
	f.displayCalls = append(f.displayCalls, orientation+":"+agentID)
	if f.displayErr != nil {
		return virdes.DisplayState{}, f.displayErr
	}
	if f.displayState != (virdes.DisplayState{}) {
		return f.displayState, nil
	}
	return virdes.DisplayState{Width: 720, Height: 1280, Orientation: orientation, Revision: 9}, nil
}
func (f *fakeVirDes) Heartbeat(context.Context, string) error { return nil }
func (f *fakeVirDes) Screenshot(context.Context) ([]byte, error) {
	f.screenshots++
	if f.pngErr != nil {
		return nil, f.pngErr
	}
	return f.png, nil
}
func (f *fakeVirDes) SaveScreenshot(_ context.Context, path string) ([]byte, []byte, error) {
	f.savePath = path
	if f.saveResponse != nil {
		return f.saveResponse, f.savedPNG, nil
	}
	return []byte(`{"path":"` + path + `","sizeBytes":100}`), f.savedPNG, nil
}
func (f *fakeVirDes) ObserveUI(_ context.Context, window string) ([]byte, error) {
	f.observeCalls++
	f.observeWindow = window
	if f.observeErr != nil {
		return nil, f.observeErr
	}
	if f.observeDocument != nil {
		return f.observeDocument, nil
	}
	return []byte(`{"snapshot":412,"windows":[],"truncated":false}`), nil
}
func (f *fakeVirDes) ResolveUI(_ context.Context, ref string) (virdes.UIElement, error) {
	f.resolveCalls++
	f.resolveRefs = append(f.resolveRefs, ref)
	if f.resolveErr != nil {
		return virdes.UIElement{}, f.resolveErr
	}
	if f.resolveElement.Ref != "" || f.resolveElement.Role != "" {
		return f.resolveElement, nil
	}
	return virdes.UIElement{Ref: ref, Role: "push button", Name: "Save", X: 420, Y: 310}, nil
}
func (f *fakeVirDes) Pace(context.Context) (virdes.Pace, error) {
	if f.pace != (virdes.Pace{}) {
		return f.pace, nil
	}
	return demoPace, nil
}
func (f *fakeVirDes) Cursor(context.Context) (virdes.CursorPosition, error) { return f.cursor, nil }
func (f *fakeVirDes) Release(context.Context, string) error                 { return nil }
func (f *fakeVirDes) ControlState(context.Context) ([]byte, error) {
	if f.controlState != nil {
		return f.controlState, nil
	}
	return []byte(`{"status":"ok","control":{"owner":"none"}}`), nil
}
func (f *fakeVirDes) StartRecording(context.Context) ([]byte, error) {
	return []byte(`{"active":true}`), nil
}
func (f *fakeVirDes) StopRecording(_ context.Context, _ bool, keepPauses bool) ([]byte, error) {
	f.stopKeepPauses = keepPauses
	if f.stopErr != nil {
		return nil, f.stopErr
	}
	if f.stopResp != nil {
		return f.stopResp, nil
	}
	return []byte(`{"status":"saved"}`), nil
}
func (f *fakeVirDes) RenderRecording(_ context.Context, name string, keepPauses bool) ([]byte, error) {
	f.renderCalls++
	f.renderName = name
	f.renderKeepPauses = keepPauses
	if f.renderErr != nil {
		return nil, f.renderErr
	}
	if f.renderResp != nil {
		return f.renderResp, nil
	}
	return []byte(`{"status":"saved","path":"/recordings/` + name + `"}`), nil
}
func (f *fakeVirDes) ReviewRecording(_ context.Context, name string) ([]byte, error) {
	f.renderName = name
	return []byte("jpeg"), f.renderErr
}
func (f *fakeVirDes) RecordingState(context.Context) ([]byte, error) {
	if len(f.recordStates) > 0 {
		state := f.recordStates[0]
		f.recordStates = f.recordStates[1:]
		return state, nil
	}
	return []byte(`{"active":false}`), nil
}
func (f *fakeVirDes) AskHuman(context.Context, string, string) (virdes.Handoff, error) {
	return virdes.Handoff{Status: "pending"}, nil
}

func (f *fakeVirDes) Handoff(context.Context) (virdes.Handoff, error) {
	return virdes.Handoff{Status: "none"}, nil
}

func (f *fakeVirDes) Evidence(context.Context) ([]byte, error) {
	return []byte(`{"files":[{"name":"virdes-20261225-090000.mp4"}]}`), nil
}
func (f *fakeVirDes) RecordingRecovery(context.Context) ([]byte, error) {
	if f.recoveryResp != nil {
		return f.recoveryResp, nil
	}
	return []byte(`{"rawPath":null,"exists":false,"sizeBytes":0,"recordingActive":false}`), nil
}
func (f *fakeVirDes) ListTerminals(context.Context) ([]byte, error) {
	return []byte(`{"sessions":[]}`), nil
}
func (f *fakeVirDes) CreateTerminal(context.Context, string, string) ([]byte, error) {
	return []byte(`{"name":"demo"}`), nil
}
func (f *fakeVirDes) TerminalCapture(context.Context, string) ([]byte, error) {
	return []byte(`{"output":"demo"}`), nil
}
func (f *fakeVirDes) TerminalSend(_ context.Context, _ string, text string, enter bool) ([]byte, error) {
	f.sentText = text
	f.sentEnter = enter
	return []byte(`{"bytesSent":1}`), nil
}
func (f *fakeVirDes) DestroyTerminal(context.Context, string) ([]byte, error) {
	return []byte(`{"status":"destroyed"}`), nil
}
func (f *fakeVirDes) OpenURL(_ context.Context, target string) ([]byte, error) {
	f.openedURL = target
	return []byte(`{"url":"` + target + `","windowId":9,"focused":true}`), nil
}
func (f *fakeVirDes) Storage(_ context.Context, action string) ([]byte, error) {
	f.storageAction = action
	return []byte(`{"action":"` + action + `","freeBytes":1024}`), nil
}
func TestSmoothMouseMoveInterpolatesFromRealCursor(t *testing.T) {
	backend := &fakeVirDes{cursor: virdes.CursorPosition{X: 0, Y: 0}}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{
		Action:     "mouse_move",
		Coordinate: []int{120, 60},
	})
	if err != nil {
		t.Fatal(err)
	}
	if result.Text != "Mouse moved to (120, 60)." {
		t.Fatalf("text = %q", result.Text)
	}
	if len(backend.actions) < 2 || len(backend.actions) > 40 {
		t.Fatalf("generated %d move actions", len(backend.actions))
	}
	last := backend.actions[len(backend.actions)-1]
	if last.Type != "move" || last.X != 120 || last.Y != 60 {
		t.Fatalf("last action = %+v", last)
	}
}

func TestSmoothMouseMoveUsesPacedBlockingSteps(t *testing.T) {
	backend := &fakeVirDes{cursor: virdes.CursorPosition{X: 0, Y: 0}}
	service := NewService(backend, "test-agent")

	_, err := service.Execute(context.Background(), Input{
		Action:     "mouse_move",
		Coordinate: []int{1200, 800},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(backend.actions) > 50 {
		t.Fatalf("generated %d actions, input batches are capped at 50", len(backend.actions))
	}
	waits := 0
	moves := 0
	for index, action := range backend.actions {
		switch action.Type {
		case "move":
			moves++
			if index > 0 && backend.actions[index-1].Type != "wait" && index != 0 {
				t.Fatalf("move at index %d was not paced: %+v", index, backend.actions)
			}
		case "wait":
			waits++
			if action.DurationMS <= 0 {
				t.Fatalf("wait = %+v, want a positive delay", action)
			}
		default:
			t.Fatalf("unexpected action = %+v", action)
		}
	}
	if moves < 2 || waits != moves-1 {
		t.Fatalf("moves = %d, waits = %d; want one wait between each move", moves, waits)
	}
	last := backend.actions[len(backend.actions)-1]
	if last.Type != "move" || last.X != 1200 || last.Y != 800 {
		t.Fatalf("last action = %+v", last)
	}
}

func TestPacedMoveUsesFrictionLikeAccelerationCurve(t *testing.T) {
	actions := (&Service{pace: demoPace}).pacedMove(0, 0, 400, 0, 10)
	wantX := []int{3, 23, 65, 127, 200, 273, 335, 377, 397, 400}
	moveIndex := 0
	for _, action := range actions {
		if action.Type != "move" {
			continue
		}
		if action.X != wantX[moveIndex] {
			t.Fatalf("move %d x = %d, want smootherstep position %d", moveIndex, action.X, wantX[moveIndex])
		}
		moveIndex++
	}
	if moveIndex != len(wantX) {
		t.Fatalf("moves = %d, want %d", moveIndex, len(wantX))
	}
	if math.Abs(frictionProgress(0)-0) > 1e-12 || math.Abs(frictionProgress(1)-1) > 1e-12 {
		t.Fatal("friction progress must start at 0 and finish at 1")
	}
}

func TestClickMovesThenClicksAndUsesOneLeaseClaim(t *testing.T) {
	backend := &fakeVirDes{cursor: virdes.CursorPosition{X: 10, Y: 10}}
	service := NewService(backend, "test-agent")

	_, err := service.Execute(context.Background(), Input{
		Action:     "double_click",
		Coordinate: []int{20, 30},
	})
	if err != nil {
		t.Fatal(err)
	}
	if backend.claims != 1 {
		t.Fatalf("claims = %d, want 1", backend.claims)
	}
	click := backend.actions[len(backend.actions)-2]
	if click.Type != "click" || click.Button != "left" || click.Count != 2 {
		t.Fatalf("click action = %+v", click)
	}
	settle := backend.actions[len(backend.actions)-1]
	if settle.Type != "wait" || settle.DurationMS != 180 {
		t.Fatalf("settle action = %+v, want 180 ms wait", settle)
	}
}

func TestInteractiveActionsLeaveAReadableSettlePause(t *testing.T) {
	backend := &fakeVirDes{cursor: virdes.CursorPosition{X: 10, Y: 10}}
	service := NewService(backend, "test-agent")

	if _, err := service.Execute(context.Background(), Input{Action: "left_click"}); err != nil {
		t.Fatal(err)
	}
	if len(backend.actions) != 2 {
		t.Fatalf("click actions = %+v, want click plus settle pause", backend.actions)
	}
	if backend.actions[0].Type != "click" || backend.actions[1].Type != "wait" || backend.actions[1].DurationMS != 180 {
		t.Fatalf("click actions = %+v, want 180 ms settle pause", backend.actions)
	}

	backend.actions = nil
	if _, err := service.Execute(context.Background(), Input{Action: "key", Key: "ctrl+l"}); err != nil {
		t.Fatal(err)
	}
	if len(backend.actions) != 2 {
		t.Fatalf("key actions = %+v, want key plus settle pause", backend.actions)
	}
	if backend.actions[0].Type != "key" || backend.actions[1].Type != "wait" || backend.actions[1].DurationMS != 180 {
		t.Fatalf("key actions = %+v, want 180 ms settle pause", backend.actions)
	}
}

func TestTypeStreamsHumanVisibleDeltas(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")
	text := strings.Repeat("VirDes types this delta. ", 8)

	result, err := service.Execute(context.Background(), Input{Action: "type", Text: text})
	if err != nil {
		t.Fatal(err)
	}
	if result.Text != "Typed 200 characters." {
		t.Fatalf("text = %q", result.Text)
	}
	if len(backend.batches) < 2 {
		t.Fatalf("batches = %d, want multiple blocking deltas", len(backend.batches))
	}
	var combined strings.Builder
	for index, batch := range backend.batches {
		if len(batch) != 1 || batch[0].Type != "text" {
			t.Fatalf("batch %d = %+v, want one text delta", index, batch)
		}
		if len([]rune(batch[0].Text)) > demoPace.TextChunk {
			t.Fatalf("batch %d contains too many characters: %d", index, len([]rune(batch[0].Text)))
		}
		combined.WriteString(batch[0].Text)
	}
	if combined.String() != text {
		t.Fatalf("combined text = %q, want %q", combined.String(), text)
	}
}

func TestTypeKeepsDeltasShortEnoughToReadAsTyping(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")
	text := strings.Repeat("typing visibly per word ", 4)

	if _, err := service.Execute(context.Background(), Input{Action: "type", Text: text}); err != nil {
		t.Fatal(err)
	}
	// Word-sized deltas let each character land at a readable cadence and keep
	// every blocking input request short enough for a human takeover.
	if len(backend.batches) < 6 {
		t.Fatalf("batches = %d, want short word-sized deltas, got %+v", len(backend.batches), backend.batches)
	}
	for index, batch := range backend.batches {
		if len(batch) != 1 || batch[0].Type != "text" {
			t.Fatalf("batch %d = %+v, want one text delta", index, batch)
		}
		if runes := len([]rune(batch[0].Text)); runes > demoPace.TextChunk {
			t.Fatalf("delta %d has %d runes, want at most %d", index, runes, demoPace.TextChunk)
		}
	}
}

func TestTypePrefersWordBoundariesForDeltas(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")
	text := strings.Repeat("smooth human timing ", 8)

	if _, err := service.Execute(context.Background(), Input{Action: "type", Text: text}); err != nil {
		t.Fatal(err)
	}
	for index, batch := range backend.batches {
		if len(batch) != 1 || batch[0].Type != "text" {
			t.Fatalf("batch %d = %+v, want one text delta", index, batch)
		}
		if index == 0 {
			continue
		}
		previous := []rune(backend.batches[index-1][0].Text)
		current := []rune(batch[0].Text)
		if len(previous) == 0 || len(current) == 0 {
			t.Fatalf("empty delta at boundary %d: previous=%q current=%q", index, backend.batches[index-1][0].Text, batch[0].Text)
		}
		if !unicode.IsSpace(previous[len(previous)-1]) && !unicode.IsSpace(current[0]) {
			t.Fatalf("delta %d splits a word: previous=%q current=%q", index, backend.batches[index-1][0].Text, batch[0].Text)
		}
	}
}

func TestDragUsesPacedPathAndButtonTransitions(t *testing.T) {
	backend := &fakeVirDes{cursor: virdes.CursorPosition{X: 0, Y: 0}}
	service := NewService(backend, "test-agent")

	_, err := service.Execute(context.Background(), Input{
		Action:          "left_click_drag",
		StartCoordinate: []int{20, 20},
		Coordinate:      []int{500, 400},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(backend.actions) > 50 {
		t.Fatalf("generated %d actions, input batches are capped at 50", len(backend.actions))
	}
	if backend.actions[len(backend.actions)-1].Type != "button" || backend.actions[len(backend.actions)-1].State != "up" {
		t.Fatalf("last action = %+v, want button up", backend.actions[len(backend.actions)-1])
	}
	waits := 0
	for _, action := range backend.actions {
		if action.Type == "drag" {
			t.Fatalf("drag should be expanded into paced actions: %+v", backend.actions)
		}
		if action.Type == "wait" {
			waits++
		}
	}
	if waits == 0 {
		t.Fatalf("actions = %+v, want paced drag movement", backend.actions)
	}
}

func TestLongDragStaysWithinInputBatchLimit(t *testing.T) {
	backend := &fakeVirDes{cursor: virdes.CursorPosition{X: 0, Y: 0}}
	service := NewService(backend, "test-agent")

	_, err := service.Execute(context.Background(), Input{
		Action:          "left_click_drag",
		StartCoordinate: []int{700, 450},
		Coordinate:      []int{1439, 899},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(backend.actions) > 50 {
		t.Fatalf("generated %d actions, want at most 50", len(backend.actions))
	}
}

func TestScreenshotIsReturnedAsImageObservation(t *testing.T) {
	backend := &fakeVirDes{png: []byte("\x89PNG\r\n\x1a\nimage")}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{Action: "screenshot"})
	if err != nil {
		t.Fatal(err)
	}
	if string(result.Image) != string(backend.png) || result.MIMEType != "image/png" {
		t.Fatalf("result = %+v", result)
	}
}

func TestWaitGoesThroughVirDesSoHumanPreemptionCanCancelIt(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{Action: "wait", Duration: 0.25})
	if err != nil {
		t.Fatal(err)
	}
	if result.Text != "Waited 0.250 seconds." {
		t.Fatalf("text = %q", result.Text)
	}
	if len(backend.actions) != 1 || backend.actions[0].Type != "wait" || backend.actions[0].DurationMS != 250 {
		t.Fatalf("actions = %+v", backend.actions)
	}
}

func TestClickWithoutCoordinateActsAtCurrentPointer(t *testing.T) {
	backend := &fakeVirDes{cursor: virdes.CursorPosition{X: 40, Y: 50}}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{Action: "left_click"})
	if err != nil {
		t.Fatal(err)
	}
	if result.Text != "left click at the current pointer." {
		t.Fatalf("text = %q", result.Text)
	}
	if len(backend.actions) != 2 || backend.actions[0].Type != "click" || backend.actions[1].Type != "wait" {
		t.Fatalf("actions = %+v", backend.actions)
	}
}

func TestSmoothMoveSkipsWhenPointerIsAlreadyThere(t *testing.T) {
	backend := &fakeVirDes{cursor: virdes.CursorPosition{X: 20, Y: 30}}
	service := NewService(backend, "test-agent")

	_, err := service.Execute(context.Background(), Input{
		Action:     "mouse_move",
		Coordinate: []int{20, 30},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(backend.actions) != 0 {
		t.Fatalf("actions = %+v", backend.actions)
	}
	if backend.claims != 0 {
		t.Fatalf("claims = %d", backend.claims)
	}
}

func TestRejectsInvalidCoordinatesBeforeCallingDesktop(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	_, err := service.Execute(context.Background(), Input{Action: "left_click", Coordinate: []int{1}})
	if err == nil {
		t.Fatal("expected coordinate validation error")
	}
	if backend.claims != 0 {
		t.Fatalf("claims = %d", backend.claims)
	}
}

func TestKeyAliasesResolveToCanonicalKeysyms(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{Action: "key", Key: "ctrl+shift+t"})
	if err != nil {
		t.Fatal(err)
	}
	if result.Text != "Pressed ctrl+shift+t." {
		t.Fatalf("text = %q", result.Text)
	}
	keyAction := backend.actions[len(backend.actions)-2]
	if len(keyAction.Keys) != 3 || keyAction.Keys[0] != "ctrl" || keyAction.Keys[1] != "shift" || keyAction.Keys[2] != "t" {
		t.Fatalf("keys = %v", keyAction.Keys)
	}
}

func TestNaturalKeyNamesResolveThroughAliases(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	for _, input := range []struct {
		sent string
		want string
	}{
		{"enter", "Return"},
		{"Enter", "Return"},
		{"esc", "Escape"},
		{"pgup", "Prior"},
		{"backspace", "BackSpace"},
		{"f5", "F5"},
	} {
		_, err := service.Execute(context.Background(), Input{Action: "key", Key: input.sent})
		if err != nil {
			t.Fatalf("key %q: %v", input.sent, err)
		}
		keyAction := backend.actions[len(backend.actions)-2]
		if len(keyAction.Keys) != 1 || keyAction.Keys[0] != input.want {
			t.Fatalf("key %q resolved to %v, want %q", input.sent, keyAction.Keys, input.want)
		}
	}
}

func TestChordFoldsUppercaseLettersToBaseKeys(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	for _, input := range []struct {
		sent string
		want []string
	}{
		{"ctrl+L", []string{"ctrl", "l"}},
		{"ctrl+shift+L", []string{"ctrl", "shift", "l"}},
		{"L", []string{"L"}},
	} {
		if _, err := service.Execute(context.Background(), Input{Action: "key", Key: input.sent}); err != nil {
			t.Fatalf("key %q: %v", input.sent, err)
		}
		keyAction := backend.actions[len(backend.actions)-2]
		if strings.Join(keyAction.Keys, "+") != strings.Join(input.want, "+") {
			t.Fatalf("key %q resolved to %v, want %v", input.sent, keyAction.Keys, input.want)
		}
	}
}

func TestTypeLimitCountsCharactersNotBytes(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	// 2000 non-ASCII characters exceed 4096 bytes but fit the character cap.
	if _, err := service.Execute(context.Background(), Input{Action: "type", Text: strings.Repeat("é", 2000)}); err != nil {
		t.Fatalf("2000-rune text rejected: %v", err)
	}
	if _, err := service.Execute(context.Background(), Input{Action: "type", Text: strings.Repeat("é", 4097)}); err == nil {
		t.Fatal("4097-rune text unexpectedly accepted")
	}
}

func TestMouseButtonHonoursCoordinateBeforePressing(t *testing.T) {
	backend := &fakeVirDes{cursor: virdes.CursorPosition{X: 0, Y: 0}}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{
		Action:     "left_mouse_down",
		Coordinate: []int{50, 60},
	})
	if err != nil {
		t.Fatal(err)
	}
	if result.Text != "Left mouse button down at (50, 60)." {
		t.Fatalf("text = %q", result.Text)
	}
	last := backend.actions[len(backend.actions)-1]
	if last.Type != "button" || last.State != "down" {
		t.Fatalf("last action = %+v, want button down", last)
	}
	moves := 0
	for _, action := range backend.actions[:len(backend.actions)-1] {
		if action.Type == "move" {
			moves++
		}
	}
	if moves == 0 {
		t.Fatalf("actions = %+v, want a move before the press", backend.actions)
	}
}

func TestTerminalSendDefaultsToPressingEnter(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	if _, err := service.Terminal(context.Background(), TerminalInput{
		Action: "send", Name: "demo", Text: "ls",
	}); err != nil {
		t.Fatal(err)
	}
	if !backend.sentEnter {
		t.Fatal("send without enter must default to pressing Enter")
	}
	enter := false
	if _, err := service.Terminal(context.Background(), TerminalInput{
		Action: "send", Name: "demo", Text: "ls", Enter: &enter,
	}); err != nil {
		t.Fatal(err)
	}
	if backend.sentEnter {
		t.Fatal("send with enter=false must not press Enter")
	}
}

func TestTerminalSendEmptyTextWithEnterPressesEnter(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	if _, err := service.Terminal(context.Background(), TerminalInput{
		Action: "send", Name: "demo",
	}); err != nil {
		t.Fatal(err)
	}
	if !backend.sentEnter || backend.sentText != "" {
		t.Fatalf("send = text %q enter %v, want bare Enter", backend.sentText, backend.sentEnter)
	}
	enter := false
	if _, err := service.Terminal(context.Background(), TerminalInput{
		Action: "send", Name: "demo", Enter: &enter,
	}); err == nil {
		t.Fatal("send with neither text nor enter must be rejected")
	}
}

func TestRejectsUnknownKeysymNames(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	// xdotool exits 0 for unknown key names; the service must reject them
	// up front so agents cannot be told a keypress succeeded silently.
	for _, bad := range []string{"enterx", "Hyper_L", "NonExistentKey"} {
		_, err := service.Execute(context.Background(), Input{Action: "key", Key: bad})
		if err == nil {
			t.Fatalf("key %q unexpectedly accepted", bad)
		}
	}
	_, err := service.Execute(context.Background(), Input{Action: "hold_key", Key: "fake_key", Duration: 0.5})
	if err == nil {
		t.Fatal("hold_key with an unknown name unexpectedly accepted")
	}
	if len(backend.actions) != 0 {
		t.Fatalf("actions = %+v", backend.actions)
	}
}

func TestScreenshotWithSavePathPersistsAndReturnsPath(t *testing.T) {
	backend := &fakeVirDes{
		png:          []byte("\x89PNG\r\n\x1a\nimage"),
		savedPNG:     []byte("\x89PNG\r\n\x1a\nimage"),
		saveResponse: []byte(`{"path":"/tmp/shot.png","sizeBytes":42}`),
	}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{
		Action:   "screenshot",
		SavePath: "/tmp/shot.png",
	})
	if err != nil {
		t.Fatal(err)
	}
	if backend.savePath != "/tmp/shot.png" {
		t.Fatalf("savePath = %q, want /tmp/shot.png", backend.savePath)
	}
	if string(result.Image) != string(backend.savedPNG) {
		t.Fatalf("PNG not returned alongside save path")
	}
	if !strings.Contains(result.Text, "/tmp/shot.png") {
		t.Fatalf("text = %q, want path in text", result.Text)
	}
	if !strings.Contains(result.Text, `"sizeBytes":42`) {
		t.Fatalf("text = %q, want save metadata without the image payload", result.Text)
	}
}

func TestScreenshotSavePathReturnsThePersistedFrame(t *testing.T) {
	// A second framebuffer capture races the save and could differ; the MCP
	// image must be the exact bytes the desktop wrote to disk.
	backend := &fakeVirDes{
		png:          []byte("\x89PNG\r\n\x1a\nlive-frame"),
		savedPNG:     []byte("\x89PNG\r\n\x1a\nsaved-frame"),
		saveResponse: []byte(`{"path":"/tmp/shot.png","sizeBytes":22}`),
	}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{
		Action:   "screenshot",
		SavePath: "/tmp/shot.png",
	})
	if err != nil {
		t.Fatal(err)
	}
	if string(result.Image) != string(backend.savedPNG) {
		t.Fatalf("PNG = %q, want the persisted frame %q", result.Image, backend.savedPNG)
	}
	if backend.screenshots != 0 {
		t.Fatalf("Screenshot() ran %d times; save_path must reuse the saved capture", backend.screenshots)
	}
	if result.MIMEType != "image/png" {
		t.Fatalf("MIMEType = %q", result.MIMEType)
	}
}

func TestScreenshotWithoutSavePathDoesNotCallSave(t *testing.T) {
	backend := &fakeVirDes{png: []byte("\x89PNG\r\n\x1a\nimage")}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{Action: "screenshot"})
	if err != nil {
		t.Fatal(err)
	}
	if backend.savePath != "" {
		t.Fatalf("savePath = %q, want empty", backend.savePath)
	}
	if backend.screenshots != 1 {
		t.Fatalf("screenshots = %d, want one capture", backend.screenshots)
	}
	if result.Text != "Current desktop screenshot." {
		t.Fatalf("text = %q", result.Text)
	}
}

func TestWaitForIdleReturnsImmediatelyWhenNoOwnerHoldsLease(t *testing.T) {
	backend := &fakeVirDes{
		controlState: []byte(`{"status":"ok","control":{"owner":"none"}}`),
	}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{Action: "wait_for_idle"})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(result.Text, "idle") {
		t.Fatalf("text = %q, want idle message", result.Text)
	}
}

func TestWaitForIdleTimesOutWhenOwnerHoldsLease(t *testing.T) {
	backend := &fakeVirDes{
		controlState: []byte(`{"status":"ok","control":{"owner":"agent","ownerId":"test-agent"}}`),
	}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{Action: "wait_for_idle", Duration: 0.1})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(result.Text, "Timed out") {
		t.Fatalf("text = %q, want timeout message", result.Text)
	}
	if !strings.Contains(result.Text, "agent") {
		t.Fatalf("text = %q, want owner in message", result.Text)
	}
}

func withRenderPoll(t *testing.T, wait, interval time.Duration) {
	t.Helper()
	oldWait, oldPoll := saveRenderWait, saveRenderPoll
	saveRenderWait, saveRenderPoll = wait, interval
	t.Cleanup(func() { saveRenderWait, saveRenderPoll = oldWait, oldPoll })
}

func TestSaveRecordingPollsRenderUntilSaved(t *testing.T) {
	withRenderPoll(t, 5*time.Second, time.Millisecond)
	backend := &fakeVirDes{
		stopResp: []byte(`{"status":"rendering","path":"/recordings/virdes-20260101-120000.mp4","rawPath":"/recordings/.virdes-20260101-120000.source.mp4","durationMs":90000}`),
		recordStates: [][]byte{
			[]byte(`{"active":false,"render":{"status":"rendering","path":"/recordings/virdes-20260101-120000.mp4"}}`),
			[]byte(`{"active":false,"render":{"status":"saved","path":"/recordings/virdes-20260101-120000.mp4","sizeBytes":2048,"durationMs":90000}}`),
		},
	}
	service := NewService(backend, "test-agent")

	result, err := service.RecordScreen(context.Background(), RecordInput{Mode: "SAVE_RECORDING"})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(result.Text, "Screen recording saved") {
		t.Fatalf("text = %q, want saved message", result.Text)
	}
	if !strings.Contains(result.Text, `"sizeBytes":2048`) {
		t.Fatalf("text = %q, want rendered size", result.Text)
	}
}

func TestSaveRecordingReturnsPollableStatusWhenRenderOutlivesWait(t *testing.T) {
	withRenderPoll(t, 5*time.Millisecond, time.Millisecond)
	backend := &fakeVirDes{
		stopResp: []byte(`{"status":"rendering","path":"/recordings/virdes-20260101-120000.mp4","durationMs":600000}`),
		recordStates: [][]byte{
			[]byte(`{"active":false,"render":{"status":"rendering","path":"/recordings/virdes-20260101-120000.mp4"}}`),
			[]byte(`{"active":false,"render":{"status":"rendering","path":"/recordings/virdes-20260101-120000.mp4"}}`),
		},
	}
	service := NewService(backend, "test-agent")

	result, err := service.RecordScreen(context.Background(), RecordInput{Mode: "SAVE_RECORDING"})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(result.Text, "still running") || !strings.Contains(result.Text, "RENDER_STATUS") {
		t.Fatalf("text = %q, want rendering/poll guidance", result.Text)
	}
}

func TestSaveRecordingReportsFailedRender(t *testing.T) {
	withRenderPoll(t, 5*time.Second, time.Millisecond)
	backend := &fakeVirDes{
		stopResp: []byte(`{"status":"rendering","path":"/recordings/virdes-20260101-120000.mp4"}`),
		recordStates: [][]byte{
			[]byte(`{"active":false,"render":{"status":"failed","path":"/recordings/virdes-20260101-120000.mp4","rawPath":"/recordings/.virdes-20260101-120000.source.mp4","error":"zoompan blew up"}}`),
		},
	}
	service := NewService(backend, "test-agent")

	result, err := service.RecordScreen(context.Background(), RecordInput{Mode: "SAVE_RECORDING"})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(result.Text, "render failed") || !strings.Contains(result.Text, "RECOVERY") {
		t.Fatalf("text = %q, want failure + recovery guidance", result.Text)
	}
}

func TestSaveRecordingConflictReportsTrackedRender(t *testing.T) {
	backend := &fakeVirDes{
		stopErr: &virdes.APIError{Status: 409, Code: "CONFLICT", Message: "no recording is active"},
		recordStates: [][]byte{
			[]byte(`{"active":false,"render":{"status":"saved","path":"/recordings/virdes-20260101-120000.mp4","sizeBytes":4096,"durationMs":1500}}`),
		},
	}
	service := NewService(backend, "test-agent")

	result, err := service.RecordScreen(context.Background(), RecordInput{Mode: "SAVE_RECORDING"})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(result.Text, "Screen recording saved") || !strings.Contains(result.Text, "virdes-20260101-120000.mp4") {
		t.Fatalf("text = %q, want tracked saved render", result.Text)
	}
}

func TestRenderStatusReturnsRecorderState(t *testing.T) {
	backend := &fakeVirDes{
		recordStates: [][]byte{
			[]byte(`{"active":false,"render":{"status":"rendering","path":"/recordings/virdes-20260101-120000.mp4"}}`),
		},
	}
	service := NewService(backend, "test-agent")

	result, err := service.RecordScreen(context.Background(), RecordInput{Mode: "RENDER_STATUS"})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(result.Text, `"status":"rendering"`) {
		t.Fatalf("text = %q, want render state document", result.Text)
	}
}

func TestRecordScreenRecoveryReturnsRawFileInfo(t *testing.T) {
	backend := &fakeVirDes{
		recoveryResp: []byte(`{"rawPath":"/home/desktop/Downloads/recordings/.virdes-20260101-120000.source.mp4","exists":true,"sizeBytes":1048576,"recordingActive":false}`),
	}
	service := NewService(backend, "test-agent")

	result, err := service.RecordScreen(context.Background(), RecordInput{Mode: "RECOVERY"})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(result.Text, "source.mp4") {
		t.Fatalf("text = %q, want raw path in text", result.Text)
	}
	if !strings.Contains(result.Text, "1048576") {
		t.Fatalf("text = %q, want sizeBytes in text", result.Text)
	}
}

func TestDesktopInfoCombinesStateAndCursor(t *testing.T) {
	backend := &fakeVirDes{
		controlState: []byte(`{"status":"ok","display":{"width":1440,"height":900},"control":{"owner":"none"}}`),
		cursor:       virdes.CursorPosition{X: 720, Y: 450, Screen: 0, Window: 12345},
	}
	service := NewService(backend, "test-agent")

	document, err := service.DesktopInfo(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if !json.Valid(document) {
		t.Fatalf("invalid JSON: %s", document)
	}
	text := string(document)
	if !strings.Contains(text, `"cursor"`) {
		t.Fatalf("text = %s, want cursor field", text)
	}
	if !strings.Contains(text, `"x":720`) || !strings.Contains(text, `"y":450`) {
		t.Fatalf("text = %s, want cursor coordinates", text)
	}
	if !strings.Contains(text, `"width":1440`) {
		t.Fatalf("text = %s, want display width", text)
	}
}

func TestDesktopInfoCarriesWorkingRules(t *testing.T) {
	backend := &fakeVirDes{controlState: []byte(`{"status":"ok"}`)}
	document, err := NewService(backend, "test-agent").DesktopInfo(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	var payload struct {
		WorkingRules []string `json:"workingRules"`
	}
	if err := json.Unmarshal(document, &payload); err != nil {
		t.Fatal(err)
	}
	rules := strings.Join(payload.WorkingRules, "\n")
	for _, want := range []string{"~/workspace/<project>", "host-project", "release_control", ".agents/skills/virtual-desktop/SKILL.md", ".agents/skills/app-demo/SKILL.md"} {
		if !strings.Contains(rules, want) {
			t.Fatalf("workingRules = %q, want %q", rules, want)
		}
	}
}

func TestDesktopInfoForwardsBrowserStatusUnchanged(t *testing.T) {
	backend := &fakeVirDes{
		controlState: []byte(`{"status":"ok","browser":{"status":"failed"},"control":{"owner":"none"}}`),
		cursor:       virdes.CursorPosition{X: 1, Y: 2},
	}
	service := NewService(backend, "test-agent")

	document, err := service.DesktopInfo(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	var payload map[string]any
	if err := json.Unmarshal(document, &payload); err != nil {
		t.Fatalf("invalid JSON: %s", document)
	}
	browser, ok := payload["browser"].(map[string]any)
	if !ok {
		t.Fatalf("browser = %v, want object", payload["browser"])
	}
	if browser["status"] != "failed" {
		t.Fatalf("browser.status = %v, want failed", browser["status"])
	}
}

func TestOpenURLActionDelegatesToVirDes(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{
		Action: "open_url",
		URL:    "http://127.0.0.1:8077",
	})
	if err != nil {
		t.Fatal(err)
	}
	if backend.openedURL != "http://127.0.0.1:8077" {
		t.Fatalf("opened url = %q", backend.openedURL)
	}
	if !strings.Contains(result.Text, "http://127.0.0.1:8077") {
		t.Fatalf("text = %q", result.Text)
	}
}

func TestOpenURLActionRequiresURL(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	if _, err := service.Execute(context.Background(), Input{Action: "open_url"}); err == nil {
		t.Fatal("expected an error when url is missing")
	}
	if backend.openedURL != "" {
		t.Fatalf("unexpected launch of %q", backend.openedURL)
	}
}

func TestSaveRecordingPassesKeepPauses(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	if _, err := service.RecordScreen(context.Background(), RecordInput{Mode: "SAVE_RECORDING", KeepPauses: true}); err != nil {
		t.Fatal(err)
	}
	if !backend.stopKeepPauses {
		t.Fatal("keepPauses was not forwarded to StopRecording")
	}
}

func TestRenderAgainPassesNameAndKeepPauses(t *testing.T) {
	backend := &fakeVirDes{
		renderResp: []byte(`{"status":"saved","path":"/recordings/virdes-20261224-120000.mp4","sizeBytes":512}`),
	}
	service := NewService(backend, "test-agent")

	result, err := service.RecordScreen(context.Background(), RecordInput{
		Mode:       "RENDER_AGAIN",
		Name:       "/recordings/sub/dir/virdes-20261224-120000.mp4",
		KeepPauses: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	if backend.renderName != "virdes-20261224-120000.mp4" {
		t.Fatalf("renderName = %q, want last path element", backend.renderName)
	}
	if !backend.renderKeepPauses {
		t.Fatal("keepPauses was not forwarded to RenderRecording")
	}
	if !strings.HasPrefix(result.Text, "Screen recording saved. ") {
		t.Fatalf("text = %q, want saved prefix", result.Text)
	}
}

func TestReviewReturnsThePictureOfANamedRecording(t *testing.T) {
	backend := &fakeVirDes{}
	service := NewService(backend, "test-agent")

	result, err := service.RecordScreen(context.Background(), RecordInput{
		Mode: "REVIEW",
		Name: "/recordings/virdes-20261224-120000.mp4",
	})
	if err != nil {
		t.Fatal(err)
	}
	if backend.renderName != "virdes-20261224-120000.mp4" {
		t.Fatalf("name = %q, want last path element", backend.renderName)
	}
	if string(result.Image) != "jpeg" || result.MIMEType != "image/jpeg" {
		t.Fatalf("result = %+v, want the JPEG", result)
	}
}

func TestRenderAgainFollowsRenderingStatus(t *testing.T) {
	withRenderPoll(t, 5*time.Second, time.Millisecond)
	backend := &fakeVirDes{
		renderResp: []byte(`{"status":"rendering","path":"/recordings/virdes-20261224-120000.mp4"}`),
		recordStates: [][]byte{
			[]byte(`{"active":false,"render":{"status":"saved","path":"/recordings/virdes-20261224-120000.mp4","sizeBytes":2048,"durationMs":90000,"videoDurationMs":80000,"skippedMs":10000}}`),
		},
	}
	service := NewService(backend, "test-agent")

	result, err := service.RecordScreen(context.Background(), RecordInput{Mode: "RENDER_AGAIN"})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(result.Text, "Screen recording saved") || !strings.Contains(result.Text, `"skippedMs":10000`) {
		t.Fatalf("text = %q, want saved render with new fields", result.Text)
	}
}

func TestRenderAgainNotFoundReachesCaller(t *testing.T) {
	backend := &fakeVirDes{
		renderErr: &virdes.APIError{Status: 404, Code: "NOT_FOUND", Message: "the source of this recording is no longer kept"},
	}
	service := NewService(backend, "test-agent")

	_, err := service.RecordScreen(context.Background(), RecordInput{Mode: "RENDER_AGAIN", Name: "missing.mp4"})
	if err == nil {
		t.Fatal("expected error")
	}
	var apiErr *virdes.APIError
	if !errors.As(err, &apiErr) || apiErr.Status != 404 {
		t.Fatalf("err = %v, want 404 APIError", err)
	}
}

func TestRecordScreenListReturnsTheEvidence(t *testing.T) {
	service := NewService(&fakeVirDes{}, "test-agent")
	result, err := service.RecordScreen(context.Background(), RecordInput{Mode: "LIST"})
	if err != nil || !strings.Contains(result.Text, "virdes-20261225-090000.mp4") {
		t.Fatalf("result = %+v, err = %v", result, err)
	}
}

func TestDesktopInfoStaysReadableWhileTheScreenIsPrivate(t *testing.T) {
	service := NewService(&privateVirDes{}, "test-agent")
	data, err := service.DesktopInfo(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(data), "screenPrivate") || strings.Contains(string(data), `"cursor"`) {
		t.Fatalf("info = %s", data)
	}
}

type privateVirDes struct{ fakeVirDes }

func (*privateVirDes) Cursor(context.Context) (virdes.CursorPosition, error) {
	return virdes.CursorPosition{}, &virdes.APIError{Status: 409, Code: "OBSERVATION_PAUSED", Message: "private"}
}

func TestInputFollowsThePaceOfTheDesktop(t *testing.T) {
	fast := virdes.Pace{CharacterMS: 6, TextMaxMS: 60_000, TextChunk: 200, SettleMS: 50, MoveSteps: 4, MoveDelayMS: 8}
	backend := &fakeVirDes{pace: fast}
	service := NewService(backend, "agent")
	if _, err := service.Execute(context.Background(), Input{Action: "left_click", Coordinate: []int{1000, 600}}); err != nil {
		t.Fatal(err)
	}
	moves := 0
	for _, action := range backend.actions {
		if action.Type == "move" {
			moves++
		}
	}
	if last := backend.actions[len(backend.actions)-1]; moves != 4 || last.DurationMS != 50 {
		t.Fatalf("moves = %d, last = %+v; want 4 moves and a 50 ms wait", moves, last)
	}

	backend.batches = nil
	if _, err := service.Execute(context.Background(), Input{Action: "type", Text: strings.Repeat("a", 1000)}); err != nil {
		t.Fatal(err)
	}
	if len(backend.batches) != 5 || backend.batches[0][0].DelayMS != 6 {
		t.Fatalf("requests = %d, first = %+v; want 5 with 6 ms", len(backend.batches), backend.batches[0])
	}
}

func TestLongTextIsTypedFasterToEndInTime(t *testing.T) {
	for length, want := range map[int]int{500: 110, 1000: 60, 4096: 14} {
		backend := &fakeVirDes{}
		if _, err := NewService(backend, "agent").Execute(context.Background(), Input{Action: "type", Text: strings.Repeat("a", length)}); err != nil {
			t.Fatal(err)
		}
		if got := backend.batches[0][0].DelayMS; got != want {
			t.Errorf("%d characters: delay = %d ms, want %d", length, got, want)
		}
	}
}
