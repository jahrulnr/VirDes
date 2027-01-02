package computer

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

const display = `{"display":{"width":1440,"height":900}}`

// batchBackend fails the input with the given number, counting from 1.
type batchBackend struct {
	fakeVirDes
	failAt    int
	failure   error
	inputs    int
	continues int
}

func newBatchBackend() *batchBackend {
	return &batchBackend{fakeVirDes: fakeVirDes{controlState: []byte(display), png: []byte("png")}}
}

func (b *batchBackend) input(actions []virdes.Action) error {
	b.inputs++
	if b.inputs == b.failAt {
		return b.failure
	}
	b.actions = append(b.actions, actions...)
	return nil
}

func (b *batchBackend) Apply(ctx context.Context, _ string, actions []virdes.Action) error {
	b.claims++
	b.recordRevision(ctx)
	return b.input(actions)
}

func (b *batchBackend) Continue(ctx context.Context, _ string, actions []virdes.Action) error {
	b.continues++
	b.recordRevision(ctx)
	return b.input(actions)
}

func batchInput(actions ...Input) Input {
	settle := 0
	return Input{Actions: actions, SettleMS: &settle}
}

var (
	pressTab   = Input{Action: "key", Key: "Tab"}
	pressEnter = Input{Action: "key", Key: "Return"}
)

func TestBatchRunsInOrderUnderOneClaim(t *testing.T) {
	backend := newBatchBackend()
	result, err := NewService(backend, "agent").Execute(context.Background(), batchInput(
		Input{Action: "left_click", Coordinate: []int{0, 300}},
		Input{Action: "type", Text: "Ada Lovelace, London"},
		pressEnter,
	))
	if err != nil {
		t.Fatal(err)
	}
	if result.Failed || string(result.Image) != "png" || backend.screenshots != 1 {
		t.Fatalf("result = %+v, screenshots = %d", result, backend.screenshots)
	}
	for _, want := range []string{"1. left click at (0, 300)", "2. Typed 20 characters", "3. Pressed Return"} {
		if !strings.Contains(result.Text, want) {
			t.Errorf("text %q lacks %q", result.Text, want)
		}
	}
	if backend.claims != 1 || backend.continues == 0 {
		t.Fatalf("claims = %d, continues = %d; only the first input may claim", backend.claims, backend.continues)
	}
}

func TestBatchWithoutScreenshot(t *testing.T) {
	backend := newBatchBackend()
	off := false
	input := batchInput(pressTab)
	input.Screenshot = &off
	result, err := NewService(backend, "agent").Execute(context.Background(), input)
	if err != nil || result.Image != nil || backend.screenshots != 0 {
		t.Fatalf("result = %+v, err = %v, screenshots = %d", result, err, backend.screenshots)
	}
}

func TestBatchStopsAtTheFirstFailure(t *testing.T) {
	backend := newBatchBackend()
	backend.failAt, backend.failure = 2, errors.New("no display")
	result, err := NewService(backend, "agent").Execute(context.Background(), batchInput(pressTab, pressEnter, pressTab, pressTab))
	if err != nil {
		t.Fatal(err)
	}
	if !result.Failed || string(result.Image) != "png" || backend.inputs != 2 {
		t.Fatalf("result = %+v, inputs = %d", result, backend.inputs)
	}
	for _, want := range []string{"Action 2 of 4 (key) failed: no display", "2 later actions did not run", "Done before that:\n1. Pressed Tab"} {
		if !strings.Contains(result.Text, want) {
			t.Errorf("text %q lacks %q", result.Text, want)
		}
	}
}

func TestBatchStopsWhenAHumanTakesControl(t *testing.T) {
	backend := newBatchBackend()
	backend.failAt = 2
	backend.failure = &virdes.APIError{Status: http.StatusConflict, Code: "CONTROL_CONFLICT", Message: "preempted"}
	result, err := NewService(backend, "agent").Execute(context.Background(), batchInput(
		Input{Action: "left_mouse_down", Coordinate: []int{5, 5}}, Input{Action: "mouse_move", Coordinate: []int{50, 50}}, pressTab,
	))
	if err != nil {
		t.Fatal(err)
	}
	if !result.Failed || result.Image != nil || !strings.Contains(result.Text, "Stopped at action 2 of 3") || !strings.Contains(result.Text, "wait_for_idle") {
		t.Fatalf("result = %+v", result)
	}
	// Nothing may follow the refusal, not even the release of the button: the
	// desktop has done that, and the pointer is the human's now.
	if backend.inputs != 2 {
		t.Fatalf("inputs = %d, want 2", backend.inputs)
	}
}

func TestBatchTreatsDisplayChangedAsAnOrdinaryFailure(t *testing.T) {
	backend := newBatchBackend()
	backend.failAt = 2
	backend.failure = &virdes.APIError{Status: http.StatusConflict, Code: "DISPLAY_CHANGED", Message: "the screen is now 720x1280"}
	result, err := NewService(backend, "agent").Execute(context.Background(), batchInput(
		Input{Action: "left_mouse_down", Coordinate: []int{5, 5}}, Input{Action: "mouse_move", Coordinate: []int{50, 50}}, pressTab,
	))
	if err != nil {
		t.Fatal(err)
	}
	// A turned screen is not a takeover: the failure path releases the held
	// button, carries the API's message, and ends with a fresh screenshot.
	if !result.Failed || string(result.Image) != "png" || backend.screenshots != 1 {
		t.Fatalf("result = %+v, screenshots = %d", result, backend.screenshots)
	}
	for _, want := range []string{"Action 2 of 3 (mouse_move) failed", "DISPLAY_CHANGED", "the screen is now 720x1280", "1 later action did not run"} {
		if !strings.Contains(result.Text, want) {
			t.Errorf("text %q lacks %q", result.Text, want)
		}
	}
	last := backend.actions[len(backend.actions)-1]
	if last.Type != "button" || last.State != "up" {
		t.Fatalf("last input = %+v, want the button released", last)
	}
}

func TestBatchReleasesAButtonItLeftDown(t *testing.T) {
	backend := newBatchBackend()
	backend.failAt, backend.failure = 2, errors.New("no display")
	if _, err := NewService(backend, "agent").Execute(context.Background(), batchInput(Input{Action: "left_mouse_down"}, pressTab)); err != nil {
		t.Fatal(err)
	}
	last := backend.actions[len(backend.actions)-1]
	if last.Type != "button" || last.State != "up" {
		t.Fatalf("last input = %+v, want the button released", last)
	}
}

func TestBatchResolvesEveryRefBeforeAnythingRuns(t *testing.T) {
	backend := newBatchBackend()
	_, err := NewService(backend, "agent").Execute(context.Background(), batchInput(
		Input{Action: "left_click", Ref: "s412e1"},
		Input{Action: "type", Text: "hi", Ref: "s412e7"},
		pressTab,
	))
	if err != nil {
		t.Fatal(err)
	}
	// The rehearsal resolves every ref first, then the real run resolves them
	// again in order.
	wantRefs := []string{"s412e1", "s412e7", "s412e1", "s412e7"}
	if strings.Join(backend.resolveRefs, ",") != strings.Join(wantRefs, ",") {
		t.Fatalf("resolve refs = %v, want %v", backend.resolveRefs, wantRefs)
	}
	if backend.inputs == 0 {
		t.Fatal("batch never applied input")
	}
}

func TestBatchStopsOnARefTheDesktopRejects(t *testing.T) {
	backend := newBatchBackend()
	backend.resolveErr = errors.New(`"s412e99" is not in the last observation. Call ui_inspect and use a ref from its answer.`)
	_, err := NewService(backend, "agent").Execute(context.Background(), batchInput(
		Input{Action: "left_click", Coordinate: []int{0, 300}},
		Input{Action: "left_click", Ref: "s412e99"},
		pressTab,
	))
	if err == nil || !strings.Contains(err.Error(), "nothing ran") || !strings.Contains(err.Error(), "not in the last observation") {
		t.Fatalf("error = %v", err)
	}
	if backend.inputs != 0 {
		t.Fatalf("inputs = %d, want nothing to run", backend.inputs)
	}
}

func TestBatchIsRefusedBeforeAnythingRuns(t *testing.T) {
	long := strings.Repeat("a", 900)
	settle := 5001
	many := make([]Input, maxBatchActions+1)
	for index := range many {
		many[index] = pressTab
	}
	for name, test := range map[string]struct {
		input Input
		want  string
	}{
		"bad key":           {batchInput(pressTab, Input{Action: "key", Key: "nope"}), "action 2 of 2 (key)"},
		"outside":           {batchInput(pressTab, Input{Action: "left_click", Coordinate: []int{1440, 10}}), "outside the 1440x900 desktop"},
		"empty text":        {batchInput(pressTab, Input{Action: "type"}), "action 2 of 2 (type)"},
		"not in a batch":    {batchInput(pressTab, Input{Action: "screenshot"}), "not possible inside actions"},
		"no action":         {batchInput(Input{Key: "Tab"}), "not possible inside actions"},
		"nested":            {batchInput(Input{Action: "wait", Actions: []Input{pressTab}}), "belong next to the list"},
		"too long":          {batchInput(Input{Action: "type", Text: long}, Input{Action: "type", Text: long}), "split it"},
		"too many":          {Input{Actions: many}, "between 1 and 60"},
		"action as well":    {Input{Action: "key", Key: "Tab", Actions: []Input{pressTab}}, "either action or actions"},
		"stray field":       {Input{Text: "a", Actions: []Input{pressTab}}, "either action or actions"},
		"orientation too":   {Input{Orientation: "portrait", Actions: []Input{pressTab}}, "either action or actions"},
		"settle too long":   {Input{Actions: []Input{pressTab}, SettleMS: &settle}, "settle_ms"},
		"nothing requested": {Input{}, "pass action"},
	} {
		t.Run(name, func(t *testing.T) {
			backend := newBatchBackend()
			_, err := NewService(backend, "agent").Execute(context.Background(), test.input)
			if err == nil || !strings.Contains(err.Error(), test.want) {
				t.Fatalf("error = %v, want %q", err, test.want)
			}
			if backend.inputs != 0 || backend.screenshots != 0 {
				t.Fatalf("inputs = %d, screenshots = %d; nothing may run", backend.inputs, backend.screenshots)
			}
		})
	}
}
