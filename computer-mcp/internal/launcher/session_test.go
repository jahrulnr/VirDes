package launcher

import (
	"context"
	"encoding/json"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// mcpClient connects an in-memory client to the launcher's server.
func mcpClient(t *testing.T, ctx context.Context, session *Session) *mcp.ClientSession {
	t.Helper()
	server, err := NewServer(ctx, "dev", session)
	if err != nil {
		t.Fatal(err)
	}
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = serverSession.Close() })
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "v1"}, nil)
	clientSession, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = clientSession.Close() })
	return clientSession
}

func toolNames(list *mcp.ListToolsResult) map[string]bool {
	names := map[string]bool{}
	for _, tool := range list.Tools {
		names[tool.Name] = true
	}
	return names
}

// Case 23: tools/list works without Docker and a call reports the problem.
func TestToolsListWithoutDocker(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	session := &Session{config: testConfig(), host: noDockerHost(cluster)}
	client := mcpClient(t, ctx, session)

	list, err := client.ListTools(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	names := toolNames(list)

	var browserTools []*mcp.Tool
	if err := json.Unmarshal(playwrightTools, &browserTools); err != nil {
		t.Fatal(err)
	}
	want := []string{"computer", "desktop_info", "ui_inspect", "runtime_status",
		"record_screen", "ask_human", "terminal", "storage", "desktop_manage"}
	for _, name := range want {
		if !names[name] {
			t.Fatalf("tools/list lacks %q", name)
		}
	}
	for _, tool := range browserTools {
		if !names[tool.Name] {
			t.Fatalf("tools/list lacks browser tool %q", tool.Name)
		}
	}
	if len(list.Tools) != len(want)+len(browserTools) {
		t.Fatalf("tools/list has %d tools, want %d", len(list.Tools), len(want)+len(browserTools))
	}

	result, err := client.CallTool(ctx, &mcp.CallToolParams{Name: "desktop_info"})
	if err != nil {
		t.Fatal(err)
	}
	if !result.IsError {
		t.Fatalf("result = %#v, want an error result", result)
	}
	text := result.Content[0].(*mcp.TextContent).Text
	if !strings.Contains(text, "Docker was not found") {
		t.Fatalf("error text = %q", text)
	}
}

// Case 24: record_screen points to desktop_manage, never to a bearer token.
func TestRecordScreenDescription(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	session := &Session{config: testConfig(), host: noDockerHost(cluster)}
	client := mcpClient(t, ctx, session)

	list, err := client.ListTools(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	for _, tool := range list.Tools {
		if tool.Name != "record_screen" {
			continue
		}
		if !strings.Contains(tool.Description, "desktop_manage") {
			t.Fatalf("description lacks desktop_manage: %q", tool.Description)
		}
		if strings.Contains(strings.ToLower(tool.Description), "bearer token") {
			t.Fatalf("description still mentions a bearer token: %q", tool.Description)
		}
		return
	}
	t.Fatal("record_screen not in tools/list")
}

// liveSession returns a session whose desktop already runs; the first Call
// connects to it, as a cold agent session would.
func liveSession(t *testing.T, cluster *fakeCluster, options endpointOptions) (*Session, *fakeDesktop) {
	t.Helper()
	desktop := cluster.addDesktop(t, "virdes-live1", "session-a", "/work", true, false, options)
	return newTestSession(cluster, testConfig()), desktop
}

// Case 25: arguments and results pass through; the start notice shows once.
func TestCallPassthroughAndNotice(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	png := []byte("\x89PNG\r\n\x1a\nfake")
	options := endpointOptions{toolHandler: func(ctx context.Context, request *mcp.CallToolRequest) (*mcp.CallToolResult, error) {
		return &mcp.CallToolResult{
			IsError: true,
			Content: []mcp.Content{
				&mcp.TextContent{Text: "echo:" + string(request.Params.Arguments)},
				&mcp.ImageContent{Data: png, MIMEType: "image/png"},
			},
		}, nil
	}}
	session, _ := liveSession(t, cluster, options)

	first, err := session.Call(ctx, "echo", rawArguments(t, map[string]any{"x": 1}), false)
	if err != nil {
		t.Fatal(err)
	}
	if !first.IsError {
		t.Fatal("isError did not pass through")
	}
	if len(first.Content) != 3 {
		t.Fatalf("first call content = %#v", first.Content)
	}
	notice, ok := first.Content[0].(*mcp.TextContent)
	if !ok || !strings.Contains(notice.Text, "virdes-live1") {
		t.Fatalf("first content = %#v, want the start notice", first.Content[0])
	}
	echo, ok := first.Content[1].(*mcp.TextContent)
	if !ok || echo.Text != `echo:{"x":1}` {
		t.Fatalf("arguments did not pass through: %#v", first.Content[1])
	}
	image, ok := first.Content[2].(*mcp.ImageContent)
	if !ok || image.MIMEType != "image/png" || string(image.Data) != string(png) {
		t.Fatalf("image content = %#v", first.Content[2])
	}

	second, err := session.Call(ctx, "echo", rawArguments(t, map[string]any{"x": 2}), false)
	if err != nil {
		t.Fatal(err)
	}
	if len(second.Content) != 2 {
		t.Fatalf("second call content = %#v, want no repeated notice", second.Content)
	}
	echo, ok = second.Content[0].(*mcp.TextContent)
	if !ok || echo.Text != `echo:{"x":2}` {
		t.Fatalf("second call arguments = %#v", second.Content[0])
	}
}

// Case 26: two calls on a cold session create exactly one desktop.
func TestConcurrentColdCallsCreateOnce(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	cluster.runDelay = 100 * time.Millisecond
	session := newTestSession(cluster, testConfig())

	var wg sync.WaitGroup
	results := make([]*mcp.CallToolResult, 2)
	errs := make([]error, 2)
	for i := range results {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			results[i], errs[i] = session.Call(ctx, "echo", nil, false)
		}(i)
	}
	wg.Wait()
	for i := range errs {
		if errs[i] != nil {
			t.Fatalf("call %d: %v", i, errs[i])
		}
		if results[i] == nil || len(results[i].Content) == 0 {
			t.Fatalf("call %d returned %#v", i, results[i])
		}
	}
	if runs := cluster.callsWith("run"); len(runs) != 1 {
		t.Fatalf("docker run calls = %d, want exactly 1", len(runs))
	}
}

// Case 27: the launcher client asks for no roots capability.
func TestDesktopClientHasNoRoots(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	session, _ := liveSession(t, cluster, endpointOptions{})

	if _, err := session.Call(ctx, "echo", nil, false); err != nil {
		t.Fatal(err)
	}
	params := connectedEndpointParams(t, cluster)
	if len(params) == 0 {
		t.Fatal("no initialize reached the desktop")
	}
	for _, raw := range params {
		if strings.Contains(string(raw), "roots") {
			t.Fatalf("initialize params advertise roots: %s", raw)
		}
	}
}

func connectedEndpointParams(t *testing.T, cluster *fakeCluster) [][]byte {
	t.Helper()
	cluster.mu.Lock()
	defer cluster.mu.Unlock()
	for _, desktop := range cluster.desktops {
		if desktop.endpoint != nil {
			return desktop.endpoint.initializeParams()
		}
	}
	return nil
}

// Case 28: the browser session survives two bad answers and then works.
func TestBrowserSessionRetries(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	options := endpointOptions{playwrightDown: 2}
	session, desktop := liveSession(t, cluster, options)

	start := time.Now()
	result, err := session.Call(ctx, "browser_echo", rawArguments(t, map[string]any{"tool": "snapshot"}), true)
	elapsed := time.Since(start)
	if err != nil {
		t.Fatal(err)
	}
	// The first content is the start notice; the echo answer follows it.
	var texts []string
	for _, content := range result.Content {
		if text, ok := content.(*mcp.TextContent); ok {
			texts = append(texts, text.Text)
		}
	}
	found := false
	for _, text := range texts {
		if strings.Contains(text, `"tool":"snapshot"`) {
			found = true
		}
	}
	if !found {
		t.Fatalf("browser answer = %q", texts)
	}
	if left := desktop.endpoint.playwrightLeft.Load(); left >= 0 {
		t.Fatalf("playwright failures left = %d, want the two programmed 502s consumed", left)
	}
	t.Logf("browser session came up after %s", elapsed)
}

// Case 29: a desktop that stops during a call says so; the next call starts it.
func TestDesktopStopsDuringCall(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	session, desktop := liveSession(t, cluster, endpointOptions{})

	if _, err := session.Call(ctx, "echo", nil, false); err != nil {
		t.Fatal(err)
	}
	if _, err := session.Call(ctx, "desktop_kill", nil, false); err == nil ||
		!strings.Contains(err.Error(), "stopped during this call") {
		t.Fatalf("err = %v, want the stopped-during-call message", err)
	}

	// Docker now reports the container stopped; a new HTTP side waits behind
	// the restart, like the ports of a started container would.
	restarted := newDesktopEndpoint(t, endpointOptions{})
	cluster.update(desktop.name, func(d *fakeDesktop) {
		d.running = false
		d.finished = time.Now()
		d.screen, d.tools = restarted.URL, restarted.URL
		d.endpoint = restarted
	})

	result, err := session.Call(ctx, "echo", nil, false)
	if err != nil {
		t.Fatal(err)
	}
	if len(result.Content) == 0 {
		t.Fatal("empty result after restart")
	}
	if !cluster.hasCallWith("start", desktop.name) {
		t.Fatal("the next call did not run docker start")
	}
}
