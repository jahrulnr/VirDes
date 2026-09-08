package mcpserver

import (
	"context"
	"crypto/subtle"
	"fmt"
	"net/http"

	"github.com/modelcontextprotocol/go-sdk/mcp"
	"github.com/relay-ai/desktop/computer-mcp/internal/computer"
)

type inspectInput struct{}

func New(service *computer.Service) *mcp.Server {
	server := mcp.NewServer(
		&mcp.Implementation{Name: "relay-computer", Version: "v0.1.0"},
		&mcp.ServerOptions{Instructions: "Operate the Relay Linux desktop. Observe before acting; human control always takes precedence. " +
			"Coordinates are framebuffer pixels (default 1440x900). Prefer desktop_info as the first call to understand the full desktop state."},
	)

	mcp.AddTool(server, &mcp.Tool{
		Name: "computer",
		Description: "Observe and control the shared Linux desktop using screenshots, smooth pointer movement, clicks, drag, typing, keys, scrolling, waits, and lease release. " +
			"Coordinates are framebuffer pixels in a 1440x900 space by default (verify with desktop_info). " +
			"The screenshot action returns an MCP ImageContent observation; set save_path (absolute .png path or bare filename) to also persist the screenshot to disk inside the relay container (bare filenames go to /tmp/relay-screenshots inside the container; absolute paths must stay under the relay screenshots, recordings, /tmp, /home/desktop, or /var/lib/relay directories) and receive the saved path in the response ('location':'container'); fetch the file with docker cp or the terminal tool when the agent runs on the host. " +
			"Supported actions: screenshot, mouse_move, left_click, right_click, middle_click, double_click, triple_click, left_click_drag, left_mouse_down, left_mouse_up, cursor_position, type, key, hold_key, scroll, wait, wait_for_idle, release_control. " +
			"wait_for_idle polls the control lease until no agent or human holds it (use duration to set the timeout, default 30s, max 120s).",
		Annotations: &mcp.ToolAnnotations{Title: "Relay computer control", ReadOnlyHint: false},
	}, func(ctx context.Context, _ *mcp.CallToolRequest, input computer.Input) (*mcp.CallToolResult, any, error) {
		result, err := service.Execute(ctx, input)
		if err != nil {
			return nil, nil, err
		}
		content := []mcp.Content{&mcp.TextContent{Text: result.Text}}
		if len(result.PNG) > 0 {
			content = append(content, &mcp.ImageContent{Data: result.PNG, MIMEType: result.MIMEType})
		}
		return &mcp.CallToolResult{Content: content}, nil, nil
	})

	mcp.AddTool(server, &mcp.Tool{
		Name:        "desktop_info",
		Description: "Get comprehensive desktop state in one call: display dimensions, control lease, recording status, showcase camera, streaming backend, uptime, and cursor position. " +
			"Use this instead of calling runtime_status + cursor_position + screenshot separately when you need a full situational snapshot. " +
			"Recommended as the first call when starting a task or after a handoff.",
		Annotations: &mcp.ToolAnnotations{Title: "Get desktop info", ReadOnlyHint: true, IdempotentHint: true},
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ inspectInput) (*mcp.CallToolResult, any, error) {
		document, err := service.DesktopInfo(ctx)
		if err != nil {
			return nil, nil, fmt.Errorf("read desktop info: %w", err)
		}
		return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: string(document)}}}, nil, nil
	})

	mcp.AddTool(server, &mcp.Tool{
		Name:        "ui_inspect",
		Description: "Read a bounded AT-SPI accessibility snapshot for semantic grounding. " +
			"Use this to find labeled controls, roles, and geometry when you need to identify UI elements by name or structure. " +
			"Canvas and Electron surfaces often lack AT-SPI detail; fall back to a computer screenshot when labels or geometry are missing or empty.",
		Annotations: &mcp.ToolAnnotations{Title: "Inspect desktop accessibility tree", ReadOnlyHint: true, IdempotentHint: true},
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ inspectInput) (*mcp.CallToolResult, any, error) {
		document, err := service.Inspect(ctx)
		if err != nil {
			return nil, nil, fmt.Errorf("inspect desktop UI: %w", err)
		}
		return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: string(document)}}}, nil, nil
	})

	mcp.AddTool(server, &mcp.Tool{
		Name:        "runtime_status",
		Description: "Read the current desktop health, display size, control lease (owner and expiry), recording state, streaming backend, and showcase camera state. " +
			"Use this to check who holds the control lease, whether a recording is active, or the display dimensions. " +
			"For a full snapshot including cursor position, prefer desktop_info.",
		Annotations: &mcp.ToolAnnotations{Title: "Read desktop runtime status", ReadOnlyHint: true, IdempotentHint: true},
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ inspectInput) (*mcp.CallToolResult, any, error) {
		document, err := service.RuntimeStatus(ctx)
		if err != nil {
			return nil, nil, fmt.Errorf("read runtime status: %w", err)
		}
		return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: string(document)}}}, nil, nil
	})

	mcp.AddTool(server, &mcp.Tool{
		Name:        "record_screen",
		Description: "Record the shared desktop to MP4 in Downloads/recordings. " +
			"Modes: START_RECORDING (begin capture), SAVE_RECORDING (stop and render the showcase camera), DISCARD_RECORDING (stop and delete), RECOVERY (check for raw capture when SAVE_RECORDING fails with 503). " +
			"SAVE_RECORDING can fail if the showcase zoompan render exceeds FFmpeg expression limits; use RECOVERY to retrieve the raw .source.mp4 path and size so the agent can recover the recording without losing it.",
		Annotations: &mcp.ToolAnnotations{Title: "Record desktop screen", ReadOnlyHint: false},
	}, func(ctx context.Context, _ *mcp.CallToolRequest, input computer.RecordInput) (*mcp.CallToolResult, any, error) {
		result, err := service.RecordScreen(ctx, input)
		if err != nil {
			return nil, nil, err
		}
		return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: result.Text}}}, nil, nil
	})

	mcp.AddTool(server, &mcp.Tool{
		Name:        "terminal",
		Description: "Manage bounded tmux terminal sessions for shell work. " +
			"Actions: list (enumerate sessions), create (start a named session with optional cwd), capture (read current pane output), send (type text with optional Enter), destroy (kill session). " +
			"Sessions persist across calls until destroyed; use capture to read output after sending commands.",
		Annotations: &mcp.ToolAnnotations{Title: "Operate tmux terminal sessions", ReadOnlyHint: false},
	}, func(ctx context.Context, _ *mcp.CallToolRequest, input computer.TerminalInput) (*mcp.CallToolResult, any, error) {
		result, err := service.Terminal(ctx, input)
		if err != nil {
			return nil, nil, err
		}
		return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: result.Text}}}, nil, nil
	})

	return server
}

func NewHTTPHandler(service *computer.Service) http.Handler {
	return mcp.NewStreamableHTTPHandler(
		func(*http.Request) *mcp.Server { return New(service) },
		&mcp.StreamableHTTPOptions{
			Stateless:           true,
			MaxRequestBodyBytes: 256 << 10,
		},
	)
}

// BearerAuth wraps a handler and requires a constant-time bearer-token match.
// It guards the external MCP listener; the internal Coddy listener stays
// token-free so the pinned Coddy configuration keeps working.
func BearerAuth(next http.Handler, token string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		supplied := r.Header.Get("Authorization")
		expected := "Bearer " + token
		if subtle.ConstantTimeCompare([]byte(supplied), []byte(expected)) != 1 {
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			w.Header().Set("Cache-Control", "no-store")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"error":{"code":"UNAUTHORIZED","message":"valid MCP bearer token required"}}`))
			return
		}
		next.ServeHTTP(w, r)
	})
}

// NewExternalHTTPHandler exposes the MCP surface over Streamable HTTP with a
// required bearer token. It is the handler for the external listener that is
// reachable from outside the desktop container.
func NewExternalHTTPHandler(service *computer.Service, token string) http.Handler {
	return BearerAuth(NewHTTPHandler(service), token)
}
