package computer

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

func TestFormatOutlineRendersWindowsElementsAndQuoting(t *testing.T) {
	document := []byte(`{"snapshot":412,"truncated":false,"windows":[
		{"title":"Untitled 1 - Mousepad","app":"mousepad","active":true,"bounds":{"x":0,"y":395,"width":642,"height":505},"elements":[
			{"ref":"s412e1","depth":1,"role":"menu","name":"File","bounds":{"x":1,"y":419,"width":40,"height":25}},
			{"depth":2,"role":"heading","name":"Notes","bounds":{"x":5,"y":450,"width":100,"height":20}},
			{"ref":"s412e7","depth":1,"role":"text","name":"","value":"hello \"world\"\nline2","states":["focused","editable"],"bounds":{"x":1,"y":444,"width":640,"height":450}}
		]}
	]}`)

	text, err := formatOutline(document, 1440, 900, false)
	if err != nil {
		t.Fatal(err)
	}
	want := "Snapshot s412, 1440x900 pixels. Refs work until the next ui_inspect.\n" +
		"\n" +
		"window \"Untitled 1 - Mousepad\" (mousepad, active) 0,395 642x505\n" +
		"  s412e1 menu \"File\" 1,419 40x25\n" +
		"    heading \"Notes\" 5,450 100x20\n" +
		"  s412e7 text value \"hello \\\"world\\\"\\nline2\" focused, editable 1,444 640x450"
	if text != want {
		t.Fatalf("outline =\n%s\nwant:\n%s", text, want)
	}
}

func TestFormatOutlineOmitsEmptyValueAndInactiveMark(t *testing.T) {
	document := []byte(`{"snapshot":7,"truncated":false,"windows":[
		{"title":"Files","app":"nautilus","active":false,"bounds":{"x":10,"y":20,"width":300,"height":200},"elements":[
			{"ref":"s7e1","depth":1,"role":"entry","name":"Path","value":"","states":[],"bounds":{"x":11,"y":30,"width":200,"height":24}}
		]}
	]}`)
	text, err := formatOutline(document, 1440, 900, false)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(text, "value") {
		t.Fatalf("empty value must be omitted: %q", text)
	}
	if !strings.Contains(text, `window "Files" (nautilus) 10,20 300x200`) {
		t.Fatalf("inactive window mark = %q", text)
	}
}

func TestFormatOutlineEmptyAndTruncated(t *testing.T) {
	empty, err := formatOutline([]byte(`{"snapshot":3,"windows":[],"truncated":false}`), 1440, 900, false)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasSuffix(empty, "No window with readable elements. Use the screenshot.") {
		t.Fatalf("empty outline = %q", empty)
	}

	truncated, err := formatOutline([]byte(`{"snapshot":4,"truncated":true,"windows":[
		{"title":"W","app":"a","active":false,"bounds":{"x":0,"y":0,"width":10,"height":10},"elements":[]}
	]}`), 1440, 900, false)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasSuffix(truncated, "The list was cut short here. Pass window to list one window only.") {
		t.Fatalf("truncated outline = %q", truncated)
	}
}

func TestUIInspectReturnsOutlineThenScreenshot(t *testing.T) {
	backend := &fakeVirDes{
		controlState:    []byte(display),
		png:             []byte("png"),
		observeDocument: []byte(`{"snapshot":412,"windows":[],"truncated":false}`),
	}
	service := NewService(backend, "test-agent")

	result, err := service.UIInspect(context.Background(), "mousepad", true)
	if err != nil {
		t.Fatal(err)
	}
	if backend.observeWindow != "mousepad" || backend.observeCalls != 1 {
		t.Fatalf("observe calls = %d window = %q", backend.observeCalls, backend.observeWindow)
	}
	if !strings.HasPrefix(result.Text, "Snapshot s412, 1440x900 pixels.") {
		t.Fatalf("text = %q", result.Text)
	}
	if string(result.Image) != "png" || result.MIMEType != "image/png" || backend.screenshots != 1 {
		t.Fatalf("result = %+v, screenshots = %d", result, backend.screenshots)
	}
}

func TestUIInspectWithoutScreenshot(t *testing.T) {
	backend := &fakeVirDes{controlState: []byte(display)}
	service := NewService(backend, "test-agent")

	result, err := service.UIInspect(context.Background(), "", false)
	if err != nil {
		t.Fatal(err)
	}
	if result.Image != nil || backend.screenshots != 0 {
		t.Fatalf("result = %+v, screenshots = %d", result, backend.screenshots)
	}
}

func TestUIInspectSaysWhenScreenshotFails(t *testing.T) {
	backend := &fakeVirDes{controlState: []byte(display), pngErr: errors.New("no display")}
	service := NewService(backend, "test-agent")

	result, err := service.UIInspect(context.Background(), "", true)
	if err != nil {
		t.Fatal(err)
	}
	if result.Image != nil {
		t.Fatalf("image = %v, want none", result.Image)
	}
	if !strings.Contains(result.Text, "The screenshot failed: no display.") {
		t.Fatalf("text = %q", result.Text)
	}
}

func TestUIInspectPropagatesObserveAndDisplayErrors(t *testing.T) {
	backend := &fakeVirDes{controlState: []byte(display), observeErr: errors.New("boom")}
	service := NewService(backend, "test-agent")
	if _, err := service.UIInspect(context.Background(), "", true); err == nil || !strings.Contains(err.Error(), "boom") {
		t.Fatalf("observe error = %v", err)
	}

	backend = &fakeVirDes{controlState: []byte(`{"status":"ok"}`)}
	service = NewService(backend, "test-agent")
	if _, err := service.UIInspect(context.Background(), "", true); err == nil {
		t.Fatal("missing display size must fail")
	}
}

func TestClickWithRefUsesResolvedPointAndNamesElement(t *testing.T) {
	backend := &fakeVirDes{cursor: virdes.CursorPosition{X: 0, Y: 0}}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{Action: "left_click", Ref: "s412e1"})
	if err != nil {
		t.Fatal(err)
	}
	if result.Text != `left click on push button "Save" at (420, 310).` {
		t.Fatalf("text = %q", result.Text)
	}
	if len(backend.resolveRefs) != 1 || backend.resolveRefs[0] != "s412e1" {
		t.Fatalf("resolve refs = %v", backend.resolveRefs)
	}
	var lastMove *virdes.Action
	for i := range backend.actions {
		if backend.actions[i].Type == "move" {
			lastMove = &backend.actions[i]
		}
	}
	if lastMove == nil || lastMove.X != 420 || lastMove.Y != 310 {
		t.Fatalf("last move = %+v, want (420, 310)", lastMove)
	}
	click := backend.actions[len(backend.actions)-2]
	if click.Type != "click" || click.Button != "left" || click.Count != 1 {
		t.Fatalf("click = %+v", click)
	}
}

func TestRefActionsCoverPointerSurface(t *testing.T) {
	cases := []struct {
		name string
		in   Input
		want string
	}{
		{"mouse_move", Input{Action: "mouse_move", Ref: "s412e1"}, `Mouse moved to push button "Save" at (420, 310).`},
		{"right_click", Input{Action: "right_click", Ref: "s412e1"}, `right click on push button "Save" at (420, 310).`},
		{"double_click", Input{Action: "double_click", Ref: "s412e1"}, `double click on push button "Save" at (420, 310).`},
		{"mouse_down", Input{Action: "left_mouse_down", Ref: "s412e1"}, `Left mouse button down on push button "Save" at (420, 310).`},
		{"mouse_up", Input{Action: "left_mouse_up", Ref: "s412e1"}, `Left mouse button up on push button "Save" at (420, 310).`},
		{"scroll", Input{Action: "scroll", Ref: "s412e1", ScrollDirection: "down", ScrollAmount: 2}, `Scrolled down by 2 on push button "Save" at (420, 310).`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			backend := &fakeVirDes{cursor: virdes.CursorPosition{X: 0, Y: 0}}
			service := NewService(backend, "test-agent")
			result, err := service.Execute(context.Background(), tc.in)
			if err != nil {
				t.Fatal(err)
			}
			if result.Text != tc.want {
				t.Fatalf("text = %q, want %q", result.Text, tc.want)
			}
			if len(backend.resolveRefs) == 0 {
				t.Fatal("ref was never resolved")
			}
		})
	}
}

func TestDragAcceptsStartRefAndRef(t *testing.T) {
	backend := &fakeVirDes{cursor: virdes.CursorPosition{X: 0, Y: 0}}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{
		Action:   "left_click_drag",
		StartRef: "s412e1",
		Ref:      "s412e2",
	})
	if err != nil {
		t.Fatal(err)
	}
	wantRefs := []string{"s412e1", "s412e2"}
	if strings.Join(backend.resolveRefs, ",") != strings.Join(wantRefs, ",") {
		t.Fatalf("resolve refs = %v, want %v", backend.resolveRefs, wantRefs)
	}
	if !strings.Contains(result.Text, `Dragged from push button "Save" at (420, 310) to push button "Save" at (420, 310).`) {
		t.Fatalf("text = %q", result.Text)
	}
}

func TestTypeWithRefClicksElementThenTypes(t *testing.T) {
	backend := &fakeVirDes{
		cursor:         virdes.CursorPosition{X: 0, Y: 0},
		resolveElement: virdes.UIElement{Ref: "s412e7", Role: "entry", Name: "Name", X: 100, Y: 200},
	}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{Action: "type", Text: "Ada", Ref: "s412e7"})
	if err != nil {
		t.Fatal(err)
	}
	if result.Text != `Typed 3 characters into entry "Name".` {
		t.Fatalf("text = %q", result.Text)
	}
	// The ref click lands before the first text delta.
	firstText := -1
	for i, action := range backend.actions {
		if action.Type == "text" {
			firstText = i
			break
		}
	}
	if firstText < 0 {
		t.Fatalf("actions = %+v, want a text delta", backend.actions)
	}
	seenClick := false
	for _, action := range backend.actions[:firstText] {
		if action.Type == "click" && action.Button == "left" {
			seenClick = true
		}
	}
	if !seenClick {
		t.Fatalf("actions before typing = %+v, want the ref click first", backend.actions[:firstText])
	}
}

func TestMovedElementIsReported(t *testing.T) {
	backend := &fakeVirDes{
		cursor: virdes.CursorPosition{X: 0, Y: 0},
		resolveElement: virdes.UIElement{
			Ref: "s412e1", Role: "push button", Name: "Save", X: 430, Y: 325, Moved: true,
		},
	}
	service := NewService(backend, "test-agent")

	result, err := service.Execute(context.Background(), Input{Action: "left_click", Ref: "s412e1"})
	if err != nil {
		t.Fatal(err)
	}
	want := `left click on push button "Save" at (430, 325). It had moved since the observation.`
	if result.Text != want {
		t.Fatalf("text = %q, want %q", result.Text, want)
	}
}

func TestRefAndCoordinateTogetherAreRefused(t *testing.T) {
	for _, in := range []Input{
		{Action: "left_click", Coordinate: []int{1, 2}, Ref: "s412e1"},
		{Action: "mouse_move", Coordinate: []int{1, 2}, Ref: "s412e1"},
		{Action: "scroll", Coordinate: []int{1, 2}, Ref: "s412e1", ScrollDirection: "down", ScrollAmount: 1},
		{Action: "type", Text: "x", Coordinate: []int{1, 2}, Ref: "s412e1"},
		{Action: "left_click_drag", StartCoordinate: []int{1, 2}, StartRef: "s412e1", Coordinate: []int{3, 4}, Ref: "s412e2"},
	} {
		backend := &fakeVirDes{}
		service := NewService(backend, "test-agent")
		_, err := service.Execute(context.Background(), in)
		if err == nil || !strings.Contains(err.Error(), "pass coordinate or ref, not both") {
			t.Fatalf("input %+v error = %v", in, err)
		}
		if backend.claims != 0 || backend.resolveCalls != 0 {
			t.Fatalf("input %+v ran anyway: claims=%d resolves=%d", in, backend.claims, backend.resolveCalls)
		}
	}
}

func TestStartRefOnlyWorksForDrag(t *testing.T) {
	for _, action := range []string{"mouse_move", "left_click", "left_mouse_down", "scroll", "type"} {
		in := Input{Action: action, StartRef: "s412e1"}
		if action == "type" {
			in.Text = "x"
		}
		if action == "scroll" {
			in.ScrollDirection, in.ScrollAmount = "down", 1
		}
		backend := &fakeVirDes{}
		service := NewService(backend, "test-agent")
		_, err := service.Execute(context.Background(), in)
		if err == nil || !strings.Contains(err.Error(), action+" does not take a ") {
			t.Fatalf("%s with start_ref error = %v", action, err)
		}
	}
}

func TestRefOnNonPointerActionIsRefused(t *testing.T) {
	for _, in := range []Input{
		{Action: "key", Key: "Tab", Ref: "s412e1"},
		{Action: "key", Key: "Tab", StartRef: "s412e1"},
		{Action: "hold_key", Key: "shift", Duration: 0.1, Ref: "s412e1"},
		{Action: "wait", Duration: 0.1, Ref: "s412e1"},
		{Action: "wait_for_idle", Duration: 1, Ref: "s412e1"},
		{Action: "open_url", URL: "https://example.com", Ref: "s412e1"},
		{Action: "release_control", Ref: "s412e1"},
		{Action: "screenshot", Ref: "s412e1"},
		{Action: "cursor_position", Ref: "s412e1"},
	} {
		backend := &fakeVirDes{}
		service := NewService(backend, "test-agent")
		_, err := service.Execute(context.Background(), in)
		if err == nil || !strings.Contains(err.Error(), in.Action+" does not take a ") {
			t.Fatalf("input %+v error = %v", in, err)
		}
		if backend.claims != 0 {
			t.Fatalf("input %+v ran anyway", in)
		}
	}
}

func TestResolveErrorPropagatesBeforeAnyInput(t *testing.T) {
	backend := &fakeVirDes{
		resolveErr: errors.New(`"s412e99" is not in the last observation. Call ui_inspect and use a ref from its answer.`),
	}
	service := NewService(backend, "test-agent")

	_, err := service.Execute(context.Background(), Input{Action: "left_click", Ref: "s412e99"})
	if err == nil || !strings.Contains(err.Error(), "not in the last observation") {
		t.Fatalf("error = %v", err)
	}
	if backend.claims != 0 {
		t.Fatalf("claims = %d, want no input after a stale ref", backend.claims)
	}
}
