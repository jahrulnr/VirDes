package mcpserver

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/jahrulnr/virdes/computer-mcp/internal/computer"
	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type fakeBackend struct{}

func (fakeBackend) Apply(context.Context, string, []virdes.Action) error { return nil }
func (fakeBackend) Continue(context.Context, string, []virdes.Action) error {
	return nil
}
func (fakeBackend) Heartbeat(context.Context, string) error { return nil }
func (fakeBackend) Screenshot(context.Context) ([]byte, error) {
	return []byte("\x89PNG\r\n\x1a\nimage"), nil
}
func (fakeBackend) SaveScreenshot(_ context.Context, path string) ([]byte, []byte, error) {
	return []byte(`{"path":"` + path + `","sizeBytes":42}`), []byte("\x89PNG\r\n\x1a\nsaved"), nil
}
func (fakeBackend) ObserveUI(context.Context, string) ([]byte, error) {
	return []byte(`{"snapshot":412,"windows":[{"title":"Untitled 1 - Mousepad","app":"mousepad","active":true,"bounds":{"x":0,"y":395,"width":642,"height":505},"elements":[{"ref":"s412e1","depth":1,"role":"menu","name":"File","bounds":{"x":1,"y":419,"width":40,"height":25}},{"ref":"s412e7","depth":1,"role":"text","name":"","value":"hello","states":["focused","editable"],"bounds":{"x":1,"y":444,"width":640,"height":450}}]}],"truncated":false}`), nil
}
func (fakeBackend) ResolveUI(context.Context, string) (virdes.UIElement, error) {
	return virdes.UIElement{Ref: "s412e1", Role: "push button", Name: "Save", X: 420, Y: 310}, nil
}
func (fakeBackend) Pace(context.Context) (virdes.Pace, error) {
	return virdes.Pace{CharacterMS: 6, TextMaxMS: 60_000, TextChunk: 200, SettleMS: 50, MoveSteps: 4, MoveDelayMS: 8}, nil
}
func (fakeBackend) Cursor(context.Context) (virdes.CursorPosition, error) {
	return virdes.CursorPosition{X: 10, Y: 20}, nil
}
func (fakeBackend) Release(context.Context, string) error { return nil }
func (fakeBackend) ControlState(context.Context) ([]byte, error) {
	return []byte(`{"status":"ok","control":{"owner":"none"},"display":{"width":1440,"height":900}}`), nil
}
func (fakeBackend) StartRecording(context.Context) ([]byte, error) {
	return []byte(`{"active":true}`), nil
}
func (fakeBackend) StopRecording(context.Context, bool, bool) ([]byte, error) {
	return []byte(`{"status":"saved"}`), nil
}
func (fakeBackend) RenderRecording(context.Context, string, bool) ([]byte, error) {
	return []byte(`{"status":"saved"}`), nil
}
func (fakeBackend) RecordingState(context.Context) ([]byte, error) {
	return []byte(`{"active":false}`), nil
}
func (fakeBackend) ReviewRecording(context.Context, string) ([]byte, error) {
	return []byte("jpeg"), nil
}
func (fakeBackend) AskHuman(context.Context, string, string) (virdes.Handoff, error) {
	return virdes.Handoff{Status: "pending"}, nil
}

func (fakeBackend) Handoff(context.Context) (virdes.Handoff, error) {
	return virdes.Handoff{Status: "none"}, nil
}

func (fakeBackend) Evidence(context.Context) ([]byte, error) {
	return []byte(`{"files":[]}`), nil
}
func (fakeBackend) RecordingRecovery(context.Context) ([]byte, error) {
	return []byte(`{"rawPath":null,"exists":false,"sizeBytes":0,"recordingActive":false}`), nil
}
func (fakeBackend) ListTerminals(context.Context) ([]byte, error) {
	return []byte(`{"sessions":[]}`), nil
}
func (fakeBackend) CreateTerminal(context.Context, string, string) ([]byte, error) {
	return []byte(`{"name":"demo"}`), nil
}
func (fakeBackend) TerminalCapture(context.Context, string) ([]byte, error) {
	return []byte(`{"output":"demo"}`), nil
}
func (fakeBackend) TerminalSend(context.Context, string, string, bool) ([]byte, error) {
	return []byte(`{"bytesSent":1}`), nil
}
func (fakeBackend) DestroyTerminal(context.Context, string) ([]byte, error) {
	return []byte(`{"status":"destroyed"}`), nil
}
func (fakeBackend) OpenURL(_ context.Context, target string) ([]byte, error) {
	return []byte(`{"url":"` + target + `","windowId":1,"focused":true}`), nil
}
func (fakeBackend) Storage(_ context.Context, action string) ([]byte, error) {
	return []byte(`{"action":"` + action + `","freeBytes":2048}`), nil
}
func (fakeBackend) SetDisplay(context.Context, string, string) (virdes.DisplayState, error) {
	return virdes.DisplayState{Width: 720, Height: 1280, Orientation: "portrait", Revision: 1}, nil
}

// recordingBackend captures the action batches applied through the virdes.
type recordingBackend struct {
	fakeBackend
	applied []virdes.Action
}

func (r *recordingBackend) Apply(_ context.Context, _ string, actions []virdes.Action) error {
	r.applied = append(r.applied, actions...)
	return nil
}

func (r *recordingBackend) Continue(ctx context.Context, agentID string, actions []virdes.Action) error {
	return r.Apply(ctx, agentID, actions)
}

func TestComputerToolReturnsMCPImageContent(t *testing.T) {
	ctx := context.Background()
	server := New(computer.NewService(fakeBackend{}, "test-agent"))
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer serverSession.Close()
	clientSession, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer clientSession.Close()

	result, err := clientSession.CallTool(ctx, &mcp.CallToolParams{
		Name:      "computer",
		Arguments: map[string]any{"action": "screenshot"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(result.Content) != 2 {
		t.Fatalf("content length = %d", len(result.Content))
	}
	image, ok := result.Content[1].(*mcp.ImageContent)
	if !ok || image.MIMEType != "image/png" || string(image.Data[:8]) != "\x89PNG\r\n\x1a\n" {
		t.Fatalf("image content = %#v", result.Content[1])
	}
}

func TestUIInspectReturnsOutlineTextAndScreenshot(t *testing.T) {
	ctx := context.Background()
	server := New(computer.NewService(fakeBackend{}, "test-agent"))
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer serverSession.Close()
	clientSession, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer clientSession.Close()

	result, err := clientSession.CallTool(ctx, &mcp.CallToolParams{Name: "ui_inspect", Arguments: map[string]any{}})
	if err != nil {
		t.Fatal(err)
	}
	if len(result.Content) != 2 {
		t.Fatalf("content = %#v, want outline text plus screenshot", result.Content)
	}
	text, ok := result.Content[0].(*mcp.TextContent)
	if !ok {
		t.Fatalf("content[0] = %#v", result.Content[0])
	}
	for _, want := range []string{
		"Snapshot s412, 1440x900 pixels. Refs work until the next ui_inspect.",
		`window "Untitled 1 - Mousepad" (mousepad, active) 0,395 642x505`,
		`  s412e1 menu "File" 1,419 40x25`,
		`  s412e7 text value "hello" focused, editable 1,444 640x450`,
	} {
		if !strings.Contains(text.Text, want) {
			t.Errorf("outline lacks %q:\n%s", want, text.Text)
		}
	}
	image, ok := result.Content[1].(*mcp.ImageContent)
	if !ok || image.MIMEType != "image/png" {
		t.Fatalf("image content = %#v", result.Content[1])
	}
}

func TestUIInspectScreenshotFalseReturnsTextOnly(t *testing.T) {
	ctx := context.Background()
	server := New(computer.NewService(fakeBackend{}, "test-agent"))
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer serverSession.Close()
	clientSession, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer clientSession.Close()

	result, err := clientSession.CallTool(ctx, &mcp.CallToolParams{
		Name:      "ui_inspect",
		Arguments: map[string]any{"screenshot": false, "window": "mousepad"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(result.Content) != 1 {
		t.Fatalf("content = %#v, want text only", result.Content)
	}
	text, ok := result.Content[0].(*mcp.TextContent)
	if !ok || !strings.HasPrefix(text.Text, "Snapshot s412") {
		t.Fatalf("content = %#v", result.Content)
	}
}

func TestUIInspectRejectsUnknownArgument(t *testing.T) {
	session := dialInMemory(t, New(computer.NewService(fakeBackend{}, "test-agent")))
	result, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name:      "ui_inspect",
		Arguments: map[string]any{"bogus": true},
	})
	if err != nil {
		t.Fatal(err)
	}
	if !result.IsError {
		t.Fatal("expected an isError result for an unknown argument")
	}
	text, _ := result.Content[0].(*mcp.TextContent)
	if !strings.Contains(text.Text, `unknown argument "bogus"`) {
		t.Fatalf("text = %q", text.Text)
	}
}

func TestToolSurfaceKeepsShowcaseCameraAutomatic(t *testing.T) {
	ctx := context.Background()
	server := New(computer.NewService(fakeBackend{}, "test-agent"))
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer serverSession.Close()
	clientSession, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer clientSession.Close()

	result, err := clientSession.ListTools(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	for _, tool := range result.Tools {
		if tool.Name == "showcase_zoom" {
			t.Fatal("showcase_zoom must not be exposed; pointer input drives the camera automatically")
		}
	}
}

func TestHTTPTransportIsStateless(t *testing.T) {
	ctx := context.Background()
	httpServer := httptest.NewServer(NewHTTPHandler(computer.NewService(fakeBackend{}, "test-agent")))
	defer httpServer.Close()

	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)
	session, err := client.Connect(ctx, &mcp.StreamableClientTransport{Endpoint: httpServer.URL}, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer session.Close()
	if session.ID() != "" {
		t.Fatalf("stateless transport returned session ID %q", session.ID())
	}

	for range 2 {
		result, err := session.CallTool(ctx, &mcp.CallToolParams{
			Name:      "computer",
			Arguments: map[string]any{"action": "cursor_position"},
		})
		if err != nil {
			t.Fatal(err)
		}
		if len(result.Content) != 1 {
			t.Fatalf("content length = %d", len(result.Content))
		}
	}
}

func TestExternalHandlerRejectsMissingOrWrongToken(t *testing.T) {
	handler := NewExternalHTTPHandler(computer.NewService(fakeBackend{}, "external-test"), "secret-token-0123456789")

	for _, header := range []string{"", "Bearer wrong-token", "secret-token-0123456789", "Basic secret-token-0123456789"} {
		req := httptest.NewRequest(http.MethodPost, "/mcp", nil)
		if header != "" {
			req.Header.Set("Authorization", header)
		}
		recorder := httptest.NewRecorder()
		handler.ServeHTTP(recorder, req)
		if recorder.Code != http.StatusUnauthorized {
			t.Fatalf("Authorization %q returned %d, want 401", header, recorder.Code)
		}
		if recorder.Body.String() != `{"error":{"code":"UNAUTHORIZED","message":"valid MCP bearer token required"}}` {
			t.Fatalf("body = %q", recorder.Body.String())
		}
	}
}

func TestExternalHandlerAcceptsValidToken(t *testing.T) {
	ctx := context.Background()
	httpServer := httptest.NewServer(NewExternalHTTPHandler(computer.NewService(fakeBackend{}, "external-test"), "secret-token-0123456789"))
	defer httpServer.Close()

	transport := &mcp.StreamableClientTransport{Endpoint: httpServer.URL}
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)

	// Without a token the handshake must fail with 401.
	if _, err := client.Connect(ctx, transport, nil); err == nil {
		t.Fatal("connection without a token unexpectedly succeeded")
	}

	authorized := mcp.StreamableClientTransport{Endpoint: httpServer.URL}
	authorized.HTTPClient = &http.Client{Transport: bearerTransport{token: "secret-token-0123456789"}}
	session, err := client.Connect(ctx, &authorized, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer session.Close()

	result, err := session.CallTool(ctx, &mcp.CallToolParams{
		Name:      "runtime_status",
		Arguments: map[string]any{},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(result.Content) != 1 {
		t.Fatalf("content length = %d", len(result.Content))
	}
}

// bearerTransport adds the Authorization header to every request.
type bearerTransport struct {
	token string
}

func (b bearerTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	clone := req.Clone(req.Context())
	clone.Header.Set("Authorization", "Bearer "+b.token)
	return http.DefaultTransport.RoundTrip(clone)
}

func TestDesktopInfoToolReturnsCombinedState(t *testing.T) {
	ctx := context.Background()
	server := New(computer.NewService(fakeBackend{}, "test-agent"))
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer serverSession.Close()
	clientSession, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer clientSession.Close()

	result, err := clientSession.CallTool(ctx, &mcp.CallToolParams{
		Name:      "desktop_info",
		Arguments: map[string]any{},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(result.Content) != 1 {
		t.Fatalf("content length = %d", len(result.Content))
	}
	text, ok := result.Content[0].(*mcp.TextContent)
	if !ok {
		t.Fatalf("content = %#v", result.Content)
	}
	if !strings.Contains(text.Text, `"cursor"`) {
		t.Fatalf("text = %q, want cursor field", text.Text)
	}
	if !strings.Contains(text.Text, `"control"`) {
		t.Fatalf("text = %q, want control field", text.Text)
	}
}

func TestComputerToolScreenshotWithSavePath(t *testing.T) {
	ctx := context.Background()
	server := New(computer.NewService(fakeBackend{}, "test-agent"))
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer serverSession.Close()
	clientSession, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer clientSession.Close()

	result, err := clientSession.CallTool(ctx, &mcp.CallToolParams{
		Name:      "computer",
		Arguments: map[string]any{"action": "screenshot", "save_path": "/tmp/shot.png"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(result.Content) != 2 {
		t.Fatalf("content length = %d, want text + image", len(result.Content))
	}
	text, ok := result.Content[0].(*mcp.TextContent)
	if !ok {
		t.Fatalf("content[0] = %#v", result.Content[0])
	}
	if !strings.Contains(text.Text, "/tmp/shot.png") {
		t.Fatalf("text = %q, want saved path", text.Text)
	}
	image, ok := result.Content[1].(*mcp.ImageContent)
	if !ok || image.MIMEType != "image/png" {
		t.Fatalf("image content = %#v", result.Content[1])
	}
}

func TestRecordScreenRecoveryMode(t *testing.T) {
	ctx := context.Background()
	server := New(computer.NewService(fakeBackend{}, "test-agent"))
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer serverSession.Close()
	clientSession, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer clientSession.Close()

	result, err := clientSession.CallTool(ctx, &mcp.CallToolParams{
		Name:      "record_screen",
		Arguments: map[string]any{"mode": "RECOVERY"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(result.Content) != 1 {
		t.Fatalf("content length = %d", len(result.Content))
	}
	text, ok := result.Content[0].(*mcp.TextContent)
	if !ok {
		t.Fatalf("content = %#v", result.Content)
	}
	if !strings.Contains(text.Text, "recovery") {
		t.Fatalf("text = %q, want recovery info", text.Text)
	}
}

func TestRecordScreenReviewReturnsAnImage(t *testing.T) {
	ctx := context.Background()
	server := New(computer.NewService(fakeBackend{}, "test-agent"))
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer serverSession.Close()
	clientSession, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer clientSession.Close()

	result, err := clientSession.CallTool(ctx, &mcp.CallToolParams{
		Name:      "record_screen",
		Arguments: map[string]any{"mode": "REVIEW"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(result.Content) != 2 {
		t.Fatalf("content = %#v, want text and image", result.Content)
	}
	image, ok := result.Content[1].(*mcp.ImageContent)
	if !ok || image.MIMEType != "image/jpeg" || string(image.Data) != "jpeg" {
		t.Fatalf("image = %#v", result.Content[1])
	}
}

func dialInMemory(t *testing.T, server *mcp.Server) *mcp.ClientSession {
	t.Helper()
	ctx := context.Background()
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { serverSession.Close() })
	clientSession, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { clientSession.Close() })
	return clientSession
}

func TestComputerSchemaDeclaresPlainArrayCoordinates(t *testing.T) {
	session := dialInMemory(t, New(computer.NewService(fakeBackend{}, "test-agent")))
	result, err := session.ListTools(context.Background(), nil)
	if err != nil {
		t.Fatal(err)
	}
	var schema map[string]any
	for _, tool := range result.Tools {
		if tool.Name != "computer" {
			continue
		}
		encoded, err := json.Marshal(tool.InputSchema)
		if err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal(encoded, &schema); err != nil {
			t.Fatal(err)
		}
	}
	if schema == nil {
		t.Fatal("computer tool not listed")
	}
	props, _ := schema["properties"].(map[string]any)
	for _, name := range []string{"coordinate", "start_coordinate"} {
		field, _ := props[name].(map[string]any)
		if field["type"] != "array" {
			t.Fatalf("%s type = %v, want a plain array so clients emit [x, y]", name, field["type"])
		}
		if field["minItems"] != float64(2) || field["maxItems"] != float64(2) {
			t.Fatalf("%s bounds = %v/%v, want 2/2", name, field["minItems"], field["maxItems"])
		}
	}
}

func TestComputerToolAcceptsItemWrappedCoordinate(t *testing.T) {
	backend := &recordingBackend{}
	session := dialInMemory(t, New(computer.NewService(backend, "test-agent")))
	result, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name: "computer",
		// The XML-style tool-call serialization some MCP clients emit wraps
		// arrays as {"item": [...]} and elements as strings.
		Arguments: map[string]any{
			"action":     "mouse_move",
			"coordinate": map[string]any{"item": []any{"525", "649"}},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	if result.IsError {
		text, _ := result.Content[0].(*mcp.TextContent)
		t.Fatalf("call returned error: %v", text)
	}
	var last *virdes.Action
	for i := range backend.applied {
		if backend.applied[i].Type == "move" {
			last = &backend.applied[i]
		}
	}
	if last == nil || last.X != 525 || last.Y != 649 {
		t.Fatalf("moves = %+v, want final move to (525, 649)", backend.applied)
	}
}

func TestComputerToolAcceptsNestedArrayCoordinateDeterministically(t *testing.T) {
	backend := &recordingBackend{}
	session := dialInMemory(t, New(computer.NewService(backend, "test-agent")))
	// The serializer wraps the pair in an extra list level on some calls;
	// every repetition of the same wire form must decode the same way.
	for attempt := 0; attempt < 20; attempt++ {
		backend.applied = nil
		result, err := session.CallTool(context.Background(), &mcp.CallToolParams{
			Name: "computer",
			Arguments: map[string]any{
				"action":     "mouse_move",
				"coordinate": []any{[]any{525, 649}},
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		if result.IsError {
			text, _ := result.Content[0].(*mcp.TextContent)
			t.Fatalf("attempt %d returned error: %v", attempt, text)
		}
		var last *virdes.Action
		for i := range backend.applied {
			if backend.applied[i].Type == "move" {
				last = &backend.applied[i]
			}
		}
		if last == nil || last.X != 525 || last.Y != 649 {
			t.Fatalf("attempt %d moves = %+v, want final move to (525, 649)", attempt, backend.applied)
		}
	}
}

func TestComputerToolAcceptsXYObjectCoordinate(t *testing.T) {
	backend := &recordingBackend{}
	session := dialInMemory(t, New(computer.NewService(backend, "test-agent")))
	result, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name: "computer",
		Arguments: map[string]any{
			"action":     "mouse_move",
			"coordinate": map[string]any{"x": 300, "y": 200},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	if result.IsError {
		text, _ := result.Content[0].(*mcp.TextContent)
		t.Fatalf("call returned error: %v", text)
	}
	var last *virdes.Action
	for i := range backend.applied {
		if backend.applied[i].Type == "move" {
			last = &backend.applied[i]
		}
	}
	if last == nil || last.X != 300 || last.Y != 200 {
		t.Fatalf("moves = %+v, want final move to (300, 200)", backend.applied)
	}
}

func TestComputerToolRejectsUnknownArguments(t *testing.T) {
	session := dialInMemory(t, New(computer.NewService(fakeBackend{}, "test-agent")))
	result, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name:      "computer",
		Arguments: map[string]any{"action": "screenshot", "bogus": true},
	})
	if err != nil {
		t.Fatal(err)
	}
	if !result.IsError {
		t.Fatal("expected an isError result for an unknown argument")
	}
	text, _ := result.Content[0].(*mcp.TextContent)
	if !strings.Contains(text.Text, `unknown argument "bogus"`) {
		t.Fatalf("text = %q", text.Text)
	}
}

func TestComputerToolOpenURLAction(t *testing.T) {
	session := dialInMemory(t, New(computer.NewService(fakeBackend{}, "test-agent")))
	result, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name:      "computer",
		Arguments: map[string]any{"action": "open_url", "url": "http://127.0.0.1:8077"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if result.IsError {
		t.Fatalf("open_url returned error: %#v", result.Content[0])
	}
	text, _ := result.Content[0].(*mcp.TextContent)
	if !strings.Contains(text.Text, "http://127.0.0.1:8077") {
		t.Fatalf("text = %q", text.Text)
	}
}

func TestWaitForIdleAction(t *testing.T) {
	ctx := context.Background()
	server := New(computer.NewService(fakeBackend{}, "test-agent"))
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer serverSession.Close()
	clientSession, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer clientSession.Close()

	result, err := clientSession.CallTool(ctx, &mcp.CallToolParams{
		Name:      "computer",
		Arguments: map[string]any{"action": "wait_for_idle"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(result.Content) != 1 {
		t.Fatalf("content length = %d", len(result.Content))
	}
	text, ok := result.Content[0].(*mcp.TextContent)
	if !ok {
		t.Fatalf("content = %#v", result.Content)
	}
	if !strings.Contains(text.Text, "idle") {
		t.Fatalf("text = %q, want idle message", text.Text)
	}
}

func TestStorageToolStatusAndPreview(t *testing.T) {
	session := dialInMemory(t, New(computer.NewService(fakeBackend{}, "test-agent")))
	for _, args := range []map[string]any{
		{"action": "status"},
		{"action": "preview"},
		{}, // missing action defaults to status
	} {
		result, err := session.CallTool(context.Background(), &mcp.CallToolParams{
			Name:      "storage",
			Arguments: args,
		})
		if err != nil {
			t.Fatalf("storage %v: %v", args, err)
		}
		if result.IsError {
			t.Fatalf("storage %v returned error: %#v", args, result.Content[0])
		}
		text, _ := result.Content[0].(*mcp.TextContent)
		if !strings.Contains(text.Text, `"freeBytes":2048`) {
			t.Fatalf("storage %v text = %q", args, text.Text)
		}
	}
}

func TestStorageToolRejectsUnknownAction(t *testing.T) {
	session := dialInMemory(t, New(computer.NewService(fakeBackend{}, "test-agent")))
	result, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name:      "storage",
		Arguments: map[string]any{"action": "DELETE"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if !result.IsError {
		t.Fatal("expected error for invalid action")
	}
}

func TestComputerSchemaDescribesActionLists(t *testing.T) {
	var schema struct {
		Required   []string
		Properties map[string]struct {
			Type     string
			MinItems int
			MaxItems int
			Items    struct {
				Properties map[string]struct{ Enum []string }
				Required   []string
			}
		}
	}
	if err := json.Unmarshal([]byte(computerInputSchema), &schema); err != nil {
		t.Fatal(err)
	}
	if len(schema.Required) != 0 {
		t.Fatalf("required = %v, want none: a call passes action or actions", schema.Required)
	}
	list := schema.Properties["actions"]
	if list.Type != "array" || list.MinItems != 1 || list.MaxItems != 60 {
		t.Fatalf("actions = %+v", list)
	}
	service := computer.NewService(fakeBackend{}, "test-agent")
	for name := range list.Items.Properties {
		if _, ok := schema.Properties[name]; !ok {
			t.Errorf("item field %q is not a field of the single action", name)
		}
	}
	off, settle := false, 0
	examples := map[string]computer.Input{
		"left_click_drag": {StartCoordinate: []int{1, 1}, Coordinate: []int{2, 2}},
		"mouse_move":      {Coordinate: []int{2, 2}},
		"type":            {Text: "a"},
		"key":             {Key: "Tab"},
		"hold_key":        {Key: "Tab", Duration: 1},
		"scroll":          {ScrollDirection: "down", ScrollAmount: 1},
	}
	for _, name := range list.Items.Properties["action"].Enum {
		step := examples[name]
		step.Action = name
		if _, err := service.Execute(context.Background(), computer.Input{
			Actions: []computer.Input{step}, Screenshot: &off, SettleMS: &settle,
		}); err != nil {
			t.Errorf("advertised action %q is refused: %v", name, err)
		}
	}
}

func TestComputerToolRunsActionLists(t *testing.T) {
	for name, arguments := range map[string]string{
		"plain":      `{"actions":[{"action":"left_click","coordinate":[0,300]},{"action":"type","text":"Ada"}],"settle_ms":0}`,
		"wrapped":    `{"actions":{"item":[{"action":"left_click","coordinate":{"item":[0,300]}},{"action":"type","text":"Ada"}]},"settle_ms":"0"}`,
		"json text":  `{"actions":"[{\"action\":\"left_click\",\"coordinate\":[0,300]},{\"action\":\"type\",\"text\":\"Ada\"}]","settle_ms":0}`,
		"text items": `{"actions":["{\"action\":\"left_click\",\"coordinate\":[0,300]}",{"action":"type","text":"Ada"}],"settle_ms":0}`,
	} {
		t.Run(name, func(t *testing.T) {
			backend := &recordingBackend{}
			session := dialInMemory(t, New(computer.NewService(backend, "test-agent")))
			result, err := session.CallTool(context.Background(), &mcp.CallToolParams{Name: "computer", Arguments: json.RawMessage(arguments)})
			if err != nil {
				t.Fatal(err)
			}
			if result.IsError || len(result.Content) != 2 {
				t.Fatalf("result = %+v", result)
			}
			if last := backend.applied[len(backend.applied)-1]; last.Type != "text" || last.Text != "Ada" {
				t.Fatalf("last input = %+v", last)
			}
		})
	}
}

func TestComputerToolReportsFailedActionListWithScreen(t *testing.T) {
	session := dialInMemory(t, New(computer.NewService(failingBackend{}, "test-agent")))
	result, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name: "computer", Arguments: json.RawMessage(`{"actions":[{"action":"key","key":"Tab"}]}`),
	})
	if err != nil {
		t.Fatal(err)
	}
	if !result.IsError || len(result.Content) != 2 {
		t.Fatalf("result = %+v, want an error with text and image", result)
	}
}

type failingBackend struct{ fakeBackend }

func (failingBackend) Apply(context.Context, string, []virdes.Action) error {
	return errors.New("no display")
}

func TestComputerToolNamesUnknownArgumentOfAStep(t *testing.T) {
	session := dialInMemory(t, New(computer.NewService(fakeBackend{}, "test-agent")))
	result, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name: "computer", Arguments: json.RawMessage(`{"actions":[{"action":"wait","duration":1},{"action":"left_click","x":4,"y":5}]}`),
	})
	if err != nil {
		t.Fatal(err)
	}
	text := result.Content[0].(*mcp.TextContent).Text
	if !result.IsError || !strings.Contains(text, `"x" in action 2`) {
		t.Fatalf("result = %q", text)
	}
}
