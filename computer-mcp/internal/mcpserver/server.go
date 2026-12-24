package mcpserver

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strconv"

	"github.com/modelcontextprotocol/go-sdk/mcp"
	"github.com/relay-ai/desktop/computer-mcp/internal/computer"
	"github.com/relay-ai/desktop/computer-mcp/internal/relay"
)

type inspectInput struct{}

// computerInputSchema is the advertised contract for the computer tool. It is
// declared explicitly instead of deriving it from computer.Input so the
// coordinate fields stay plain JSON arrays: the generated form used a
// ["null", "array"] union that real clients serialize ambiguously (one
// observed client wraps the pair as {"item": [x, y]}). Pointer-targeted
// actions omit coordinate entirely to act at the current pointer.
const computerInputSchema = `{
  "type": "object",
  "properties": {
    "action": {"type": "string", "description": "required,GUI action to perform"},
    "coordinate": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": "optional target [x,y] in desktop pixels; omit to act at the current pointer"},
    "start_coordinate": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": "drag start [x,y] in desktop pixels"},
    "text": {"type": "string", "description": "text to type at the focused control"},
    "key": {"type": "string", "description": "key or plus-separated key combination such as ctrl+l"},
    "duration": {"type": "number", "description": "in seconds; wait uses 0-10, wait_for_idle uses 0-120 (default 30)"},
    "scroll_direction": {"type": "string", "description": "up, down, left, or right"},
    "scroll_amount": {"type": "integer", "description": "scroll detents from 1 to 10"},
    "save_path": {"type": "string", "description": "optional,absolute file path to save screenshot to disk; when set, screenshot is saved and path is returned"},
    "url": {"type": "string", "description": "http or https URL for open_url; opens a new Chromium window on it inside the desktop session"}
  },
  "required": ["action"],
  "additionalProperties": false
}`

func New(service *computer.Service) *mcp.Server {
	server := mcp.NewServer(
		&mcp.Implementation{Name: "relay-computer", Version: "v0.1.0"},
		&mcp.ServerOptions{Instructions: "Operate the Relay Linux desktop. Observe before acting; human control always takes precedence. " +
			"Coordinates are framebuffer pixels (default 1440x900). Call desktop_info first: it returns the desktop state and the working rules to follow until you finish. " +
			"For a demo or showcase video of an app, run the real app here and record it with record_screen."},
	)

	server.AddTool(&mcp.Tool{
		Name: "computer",
		Description: "Observe and control the shared Linux desktop using screenshots, smooth pointer movement, clicks, drag, typing, keys, scrolling, waits, browser launch, and lease release. " +
			"Coordinates are framebuffer pixels in a 1440x900 space by default (verify with desktop_info). " +
			"The screenshot action returns an MCP ImageContent observation holding the raw, unzoomed 1440x900 framebuffer; the camera affects only the observer view and saved recordings, never this image. " +
			"Set save_path (absolute .png path or bare filename) to also persist the screenshot inside the relay container (bare filenames go to /tmp/relay-screenshots inside the container; absolute paths must stay under the relay screenshots, recordings, /tmp, /home/desktop, or /var/lib/relay directories) and receive the saved path in the response ('location':'container'); files saved under the screenshots dir also report a downloadPath and can be fetched with a plain GET /api/v1/screenshots/<name> on this same MCP listener origin, which helps clients that cannot render MCP image content. " +
			"Supported actions: screenshot, mouse_move, left_click, right_click, middle_click, double_click, triple_click, left_click_drag, left_mouse_down, left_mouse_up, cursor_position, type, key, hold_key, scroll, wait, wait_for_idle, open_url, release_control. " +
			"type accepts full Unicode text. Pointer-targeted actions accept an optional coordinate [x,y]; without one they act at the current pointer. In a key chord a single uppercase letter means its base key (ctrl+L is ctrl+l; use ctrl+shift+l for the shifted keysym). " +
			"open_url opens an http or https URL in the desktop browser and applies the canonical window placement. Terminal sessions run as the desktop user and can also open GUI windows. " +
			"wait_for_idle polls the control lease until no agent or human holds it (use duration to set the timeout, default 30s, max 120s).",
		InputSchema: json.RawMessage(computerInputSchema),
		Annotations: &mcp.ToolAnnotations{Title: "Relay computer control", ReadOnlyHint: false},
	}, computerToolHandler(service))

	mcp.AddTool(server, &mcp.Tool{
		Name: "desktop_info",
		Description: "Get comprehensive desktop state in one call: display dimensions, control lease, recording status, showcase camera, streaming backend, uptime, cursor position, and the working rules for this desktop. " +
			"Use this instead of calling runtime_status + cursor_position + screenshot separately when you need a full situational snapshot. " +
			"Make this the first call of every task, and call it again after a handoff.",
		Annotations: &mcp.ToolAnnotations{Title: "Get desktop info", ReadOnlyHint: true, IdempotentHint: true},
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ inspectInput) (*mcp.CallToolResult, any, error) {
		document, err := service.DesktopInfo(ctx)
		if err != nil {
			return nil, nil, fmt.Errorf("read desktop info: %w", err)
		}
		return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: string(document)}}}, nil, nil
	})

	mcp.AddTool(server, &mcp.Tool{
		Name: "ui_inspect",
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
		Name: "runtime_status",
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
		Name: "record_screen",
		Description: "Record the shared desktop to MP4 in Downloads/recordings: a demo, showcase, or walkthrough video of a real app. " +
			"For such a video, first read the app-demo skill, also at ~/.agents/skills/app-demo/SKILL.md in the desktop (read it through terminal). " +
			"Modes: START_RECORDING (begin capture), SAVE_RECORDING (stop capture and render the video), DISCARD_RECORDING (stop and delete), RENDER_STATUS (poll the background render job), REVIEW (one picture with frames of a saved recording, to check it before you hand it over), RENDER_AGAIN (render one of the last takes again), RECOVERY (raw capture info when a render fails). " +
			"The camera is planned after the take: it zooms in where you worked, holds still, and leaves out pauses in which nothing happened, so think as long as you need and do not edit the video. The answer reports videoDurationMs and skippedMs; pass keep_pauses to keep every pause. " +
			"SAVE_RECORDING stops capture immediately and waits a bounded time for the render; on multi-minute takes that outlive the wait it answers with a 'rendering' status instead of timing out — keep polling RENDER_STATUS until it reports saved (with path and sizeBytes) or failed. " +
			"When a render fails the raw .source.mp4 is retained; RECOVERY reports its path, size, and a downloadPath the control API serves to operator or human tokens.",
		Annotations: &mcp.ToolAnnotations{Title: "Record desktop screen", ReadOnlyHint: false},
	}, func(ctx context.Context, _ *mcp.CallToolRequest, input computer.RecordInput) (*mcp.CallToolResult, any, error) {
		result, err := service.RecordScreen(ctx, input)
		if err != nil {
			return nil, nil, err
		}
		return toolResult(result), nil, nil
	})

	mcp.AddTool(server, &mcp.Tool{
		Name: "terminal",
		Description: "Manage bounded tmux terminal sessions for shell work. In the container, shells run as the desktop user and can open GUI windows in the desktop session. " +
			"Actions: list (enumerate sessions), create (start a named session with optional cwd), capture (read current pane output), send (type text; Enter follows unless enter=false, and an empty text with enter presses Enter alone), destroy (kill session). " +
			"Sessions persist across calls until destroyed; use capture to read output after sending commands. " +
			"To install a language or system package, send `relay-install NAME...`, for example `relay-install go postgresql-client`; there is no sudo and no approval step.",
		Annotations: &mcp.ToolAnnotations{Title: "Operate tmux terminal sessions", ReadOnlyHint: false},
	}, func(ctx context.Context, _ *mcp.CallToolRequest, input computer.TerminalInput) (*mcp.CallToolResult, any, error) {
		result, err := service.Terminal(ctx, input)
		if err != nil {
			return nil, nil, err
		}
		return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: result.Text}}}, nil, nil
	})

	mcp.AddTool(server, &mcp.Tool{
		Name: "storage",
		Description: "Inspect and manage desktop disk usage inside the container. " +
			"Actions: status (free/total bytes, per-category usage, warnings, last cleanup job), " +
			"preview (report what an age-based cleanup would reclaim without deleting anything), " +
			"run (start a background cleanup of aged scratch/temp files and oversized native caches). " +
			"preview and run return a job document immediately; poll status until job.state is completed or failed. " +
			"Cleanup only ever touches ~/scratch, ~/.cache/tmp, and native caches under ~/.cache; " +
			"Downloads, recordings, screenshots, artifacts, and workspace projects are report-only.",
		Annotations: &mcp.ToolAnnotations{Title: "Manage desktop storage", ReadOnlyHint: false},
	}, func(ctx context.Context, _ *mcp.CallToolRequest, input computer.StorageInput) (*mcp.CallToolResult, any, error) {
		document, err := service.Storage(ctx, input)
		if err != nil {
			return nil, nil, fmt.Errorf("storage request failed: %w", err)
		}
		return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: string(document)}}}, nil, nil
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

// ScreenshotProxyHandler serves a screenshot previously saved under the relay
// screenshots directory. It lets MCP-only clients fetch the raw, unzoomed
// framebuffer PNG with a plain GET on this listener's origin when their
// transport cannot render MCP image content.
func ScreenshotProxyHandler(service *computer.Service) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		data, err := service.ScreenshotFile(r.Context(), r.PathValue("name"))
		if err != nil {
			var apiErr *relay.APIError
			status := http.StatusBadGateway
			message := "screenshot fetch failed"
			if errors.As(err, &apiErr) {
				status = apiErr.Status
				message = apiErr.Message
			}
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			w.Header().Set("Cache-Control", "no-store")
			w.WriteHeader(status)
			_, _ = w.Write([]byte(`{"error":{"code":"SCREENSHOT_FETCH","message":` + strconv.Quote(message) + `}}`))
			return
		}
		w.Header().Set("Content-Type", "image/png")
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		_, _ = w.Write(data)
	})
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

// computerToolHandler decodes computer arguments manually so encodings some
// clients produce for arrays and numbers can be normalized before the typed
// service layer sees them. Tool errors are reported as isError results, the
// same contract the typed tool handlers use.
func computerToolHandler(service *computer.Service) mcp.ToolHandler {
	return func(ctx context.Context, request *mcp.CallToolRequest) (*mcp.CallToolResult, error) {
		var input computer.Input
		if raw := request.Params.Arguments; len(raw) > 0 {
			normalized := normalizeComputerArguments(raw)
			if unknown := unknownComputerArgument(normalized); unknown != "" {
				result := &mcp.CallToolResult{}
				result.SetError(fmt.Errorf("unknown argument %q", unknown))
				return result, nil
			}
			if err := json.Unmarshal(normalized, &input); err != nil {
				result := &mcp.CallToolResult{}
				result.SetError(fmt.Errorf("invalid arguments: %w", err))
				return result, nil
			}
		}
		result, err := service.Execute(ctx, input)
		if err != nil {
			failed := &mcp.CallToolResult{}
			failed.SetError(err)
			return failed, nil
		}
		return toolResult(result), nil
	}
}

// toolResult carries the text of a result and its image, when there is one.
func toolResult(result computer.Result) *mcp.CallToolResult {
	content := []mcp.Content{&mcp.TextContent{Text: result.Text}}
	if len(result.Image) > 0 {
		content = append(content, &mcp.ImageContent{Data: result.Image, MIMEType: result.MIMEType})
	}
	return &mcp.CallToolResult{Content: content}
}
