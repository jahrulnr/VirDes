package virdes

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
)

const maxResponseBytes = 8 << 20

type APIError struct {
	Status  int
	Code    string
	Message string
}

func (e *APIError) Error() string {
	return fmt.Sprintf("virdes API %s (%d): %s", e.Code, e.Status, e.Message)
}

type Action struct {
	Type       string   `json:"type"`
	X          int      `json:"x,omitempty"`
	Y          int      `json:"y,omitempty"`
	ToX        int      `json:"toX,omitempty"`
	ToY        int      `json:"toY,omitempty"`
	Button     string   `json:"button,omitempty"`
	State      string   `json:"state,omitempty"`
	Count      int      `json:"count,omitempty"`
	Text       string   `json:"text,omitempty"`
	DelayMS    int      `json:"delayMs,omitempty"`
	Keys       []string `json:"keys,omitempty"`
	Key        string   `json:"key,omitempty"`
	DurationMS int      `json:"durationMs,omitempty"`
	Delta      int      `json:"delta,omitempty"`
	Direction  string   `json:"direction,omitempty"`
}

// MarshalJSON keeps x and y of a move even when they are 0: the left and top
// edges of the desktop are ordinary targets.
func (a Action) MarshalJSON() ([]byte, error) {
	type plain Action
	if a.Type != "move" {
		return json.Marshal(plain(a))
	}
	return json.Marshal(struct {
		plain
		X int `json:"x"`
		Y int `json:"y"`
	}{plain(a), a.X, a.Y})
}

type CursorPosition struct {
	X      int `json:"x"`
	Y      int `json:"y"`
	Screen int `json:"screen"`
	Window int `json:"window"`
}

type Client struct {
	baseURL string
	token   string
	http    *http.Client
}

func NewClient(baseURL, token string, client *http.Client) (*Client, error) {
	parsed, err := url.Parse(strings.TrimRight(baseURL, "/"))
	if err != nil || parsed.Scheme == "" || parsed.Host == "" || parsed.RawQuery != "" || parsed.User != nil {
		return nil, fmt.Errorf("invalid VirDes base URL")
	}
	if parsed.Scheme != "http" && parsed.Scheme != "https" {
		return nil, fmt.Errorf("VirDes base URL must use http or https")
	}
	if len(token) < 12 {
		return nil, fmt.Errorf("VirDes operator token must contain at least 12 characters")
	}
	if client == nil {
		client = http.DefaultClient
	}
	return &Client{baseURL: parsed.String(), token: token, http: client}, nil
}

// Pace is how fast agent input runs now. The desktop decides it from the active
// profile; the values live in desktop/control/profiles.py.
type Pace struct {
	CharacterMS int `json:"characterMs"`
	TextMaxMS   int `json:"textMaxMs"`
	TextChunk   int `json:"textChunk"`
	SettleMS    int `json:"settleMs"`
	MoveSteps   int `json:"moveSteps"`
	MoveDelayMS int `json:"moveDelayMs"`
}

func (c *Client) Pace(ctx context.Context) (Pace, error) {
	var document struct {
		Pace Pace `json:"pace"`
	}
	if err := c.doJSON(ctx, http.MethodGet, "/api/v1/profile", nil, &document); err != nil {
		return Pace{}, err
	}
	pace := document.Pace
	if min(pace.CharacterMS, pace.TextMaxMS, pace.TextChunk, pace.SettleMS, pace.MoveSteps, pace.MoveDelayMS) < 1 {
		return Pace{}, errors.New("desktop returned an invalid input pace")
	}
	return pace, nil
}

func (c *Client) Claim(ctx context.Context, agentID string) error {
	return c.doJSON(ctx, http.MethodPost, "/api/v1/control/agent/claim", map[string]any{"agentId": agentID}, nil)
}

func (c *Client) Heartbeat(ctx context.Context, agentID string) error {
	return c.doJSON(ctx, http.MethodPost, "/api/v1/control/agent/heartbeat", map[string]any{"agentId": agentID}, nil)
}

func (c *Client) Release(ctx context.Context, agentID string) error {
	return c.doJSON(ctx, http.MethodPost, "/api/v1/control/agent/release", map[string]any{"agentId": agentID}, nil)
}

func (c *Client) Apply(ctx context.Context, agentID string, actions []Action) error {
	if err := c.Claim(ctx, agentID); err != nil {
		return err
	}
	return c.Continue(ctx, agentID, actions)
}

// Continue sends input under the lease of an earlier Apply. The desktop answers
// with a conflict when that lease is gone, even if nobody holds one now.
func (c *Client) Continue(ctx context.Context, agentID string, actions []Action) error {
	body := map[string]any{
		"agentId": agentID,
		"actions": actions,
	}
	if revision, ok := DisplayRevision(ctx); ok {
		body["displayRevision"] = revision
	}
	return c.doJSON(ctx, http.MethodPost, "/api/v1/input", body, nil)
}

// DisplayState is the answer POST /api/v1/display returns after a turn: the
// new geometry, the orientation it landed on, and the revision the screen now
// carries.
type DisplayState struct {
	Width       int    `json:"width"`
	Height      int    `json:"height"`
	Orientation string `json:"orientation"`
	Revision    int    `json:"revision"`
}

// SetDisplay turns the screen to the named orientation under the agent lease.
func (c *Client) SetDisplay(ctx context.Context, orientation, agentID string) (DisplayState, error) {
	var state DisplayState
	err := c.doJSON(ctx, http.MethodPost, "/api/v1/display", map[string]any{
		"orientation": orientation,
		"agentId":     agentID,
	}, &state)
	return state, err
}

// displayRevisionKey carries the display.revision of the screen a coordinate
// input was read from, so /api/v1/input can refuse it once the screen has
// turned. It travels on the context because the value is per input call and
// must pass unchanged through the batch wrapper to the client.
type displayRevisionKey struct{}

// WithDisplayRevision marks ctx so the next /api/v1/input call reports the
// revision the coordinates were captured at.
func WithDisplayRevision(ctx context.Context, revision int) context.Context {
	return context.WithValue(ctx, displayRevisionKey{}, revision)
}

// DisplayRevision reports the revision WithDisplayRevision attached, if any.
func DisplayRevision(ctx context.Context) (int, bool) {
	revision, ok := ctx.Value(displayRevisionKey{}).(int)
	return revision, ok
}

func (c *Client) Screenshot(ctx context.Context) ([]byte, error) {
	response, err := c.request(ctx, http.MethodGet, "/api/v1/screenshot", nil)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	image, err := io.ReadAll(io.LimitReader(response.Body, maxResponseBytes+1))
	if err != nil {
		return nil, fmt.Errorf("read screenshot: %w", err)
	}
	if len(image) > maxResponseBytes {
		return nil, fmt.Errorf("screenshot exceeds 8 MiB")
	}
	if len(image) < 8 || string(image[:8]) != "\x89PNG\r\n\x1a\n" {
		return nil, fmt.Errorf("desktop returned an invalid PNG screenshot")
	}
	return image, nil
}

// UIElement is the live pointer target POST /api/v1/ui/resolve reports for
// a ui_inspect ref: where to click and whether the element moved since the
// observation.
type UIElement struct {
	Ref   string `json:"ref"`
	Role  string `json:"role"`
	Name  string `json:"name"`
	X     int    `json:"x"`
	Y     int    `json:"y"`
	Moved bool   `json:"moved"`
}

// ObserveUI asks the desktop session for the compact ui_inspect outline.
// An empty window observes every window; "active" selects the X-active one.
func (c *Client) ObserveUI(ctx context.Context, window string) ([]byte, error) {
	body := map[string]any{}
	if window != "" {
		body["window"] = window
	}
	response, err := c.request(ctx, http.MethodPost, "/api/v1/ui/observe", body)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

// ResolveUI re-validates a ui_inspect ref against the live tree and returns
// the element's current click point. A 410 means the ref went stale: the
// returned error carries only the desktop's message so callers can pass it
// on without the API envelope.
func (c *Client) ResolveUI(ctx context.Context, ref string) (UIElement, error) {
	var element UIElement
	response, err := c.request(ctx, http.MethodPost, "/api/v1/ui/resolve", map[string]any{"ref": ref})
	if err != nil {
		return element, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		var apiErr *APIError
		if errors.As(err, &apiErr) && apiErr.Status == http.StatusGone {
			return element, errors.New(apiErr.Message)
		}
		return element, err
	}
	decoder := json.NewDecoder(io.LimitReader(response.Body, maxResponseBytes+1))
	if err := decoder.Decode(&element); err != nil {
		return element, fmt.Errorf("decode VirDes response: %w", err)
	}
	return element, nil
}

func (c *Client) Cursor(ctx context.Context) (CursorPosition, error) {
	var position CursorPosition
	err := c.doJSON(ctx, http.MethodGet, "/api/v1/cursor", nil, &position)
	return position, err
}

func (c *Client) ControlState(ctx context.Context) ([]byte, error) {
	response, err := c.request(ctx, http.MethodGet, "/api/v1/health", nil)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

// LeaseState mirrors the control lease document returned by
// GET /api/v1/control: who currently drives the desktop and under which
// identity.
type LeaseState struct {
	Owner   string `json:"owner"`
	OwnerID string `json:"ownerId"`
	// Takeovers counts how often a person took control since the desktop started.
	Takeovers int `json:"takeovers"`
}

// Lease reads the authoritative control-lease state without mutating it.
func (c *Client) Lease(ctx context.Context) (LeaseState, error) {
	var state LeaseState
	err := c.doJSON(ctx, http.MethodGet, "/api/v1/control", nil, &state)
	return state, err
}

// RecordingState returns the recorder state document, including the render
// job status a SAVE stop left running in the background.
func (c *Client) RecordingState(ctx context.Context) ([]byte, error) {
	response, err := c.request(ctx, http.MethodGet, "/api/v1/recording", nil)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

// Handoff is the agent's request that a person takes over.
type Handoff struct {
	Status      string `json:"status"`
	Reason      string `json:"reason"`
	Note        string `json:"note"`
	ExpiresInMs int64  `json:"expiresInMs"`
}

// AskHuman opens a request, or continues the one with the same reason.
func (c *Client) AskHuman(ctx context.Context, agentID, reason string) (Handoff, error) {
	var state Handoff
	err := c.doJSON(ctx, http.MethodPost, "/api/v1/handoff", map[string]any{"agentId": agentID, "reason": reason}, &state)
	return state, err
}

// Handoff reads the current or last request.
func (c *Client) Handoff(ctx context.Context) (Handoff, error) {
	var state Handoff
	err := c.doJSON(ctx, http.MethodGet, "/api/v1/handoff", nil, &state)
	return state, err
}

// Evidence lists the saved recordings and screenshots, newest first.
func (c *Client) Evidence(ctx context.Context) ([]byte, error) {
	response, err := c.request(ctx, http.MethodGet, "/api/v1/evidence", nil)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

func (c *Client) StartRecording(ctx context.Context) ([]byte, error) {
	response, err := c.request(ctx, http.MethodPost, "/api/v1/recording/start", map[string]any{})
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

func (c *Client) StopRecording(ctx context.Context, discard bool, keepPauses bool) ([]byte, error) {
	path := "/api/v1/recording/stop"
	body := map[string]any{}
	if discard {
		path = "/api/v1/recording/discard"
	} else if keepPauses {
		body["keepPauses"] = true
	}
	response, err := c.request(ctx, http.MethodPost, path, body)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

// RenderRecording asks the desktop to render a kept take again. An empty
// name picks the newest kept take; keepPauses preserves pauses in the render.
func (c *Client) RenderRecording(ctx context.Context, name string, keepPauses bool) ([]byte, error) {
	body := map[string]any{}
	if name != "" {
		body["name"] = name
	}
	if keepPauses {
		body["keepPauses"] = true
	}
	response, err := c.request(ctx, http.MethodPost, "/api/v1/recording/render", body)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

// ReviewRecording returns a JPEG with evenly spaced frames of a saved
// recording. An empty name picks the newest one.
func (c *Client) ReviewRecording(ctx context.Context, name string) ([]byte, error) {
	body := map[string]any{}
	if name != "" {
		body["name"] = name
	}
	response, err := c.request(ctx, http.MethodPost, "/api/v1/recording/review", body)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

// NoteActivity marks on the recording timeline that the agent acted outside
// /api/v1/input (for example a browser tool call). It is best-effort: the
// desktop answers 204 whether or not a capture is running.
func (c *Client) NoteActivity(ctx context.Context) error {
	return c.doJSON(ctx, http.MethodPost, "/api/v1/recording/activity", map[string]any{}, nil)
}

// SaveScreenshot asks the desktop to capture one frame, persist it at path,
// and echo the saved PNG back. The returned metadata drops the image payload;
// the returned bytes are exactly what was written to disk, so a caller showing
// them can never drift from the persisted frame the way a second capture could.
func (c *Client) SaveScreenshot(ctx context.Context, path string) ([]byte, []byte, error) {
	response, err := c.request(ctx, http.MethodPost, "/api/v1/screenshot/save", map[string]any{
		"path":         path,
		"includeImage": true,
	})
	if err != nil {
		return nil, nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, nil, err
	}
	data, err := readLimited(response.Body, maxResponseBytes)
	if err != nil {
		return nil, nil, err
	}
	var document map[string]json.RawMessage
	if err := json.Unmarshal(data, &document); err != nil {
		return nil, nil, fmt.Errorf("decode screenshot save response: %w", err)
	}
	rawPNG, ok := document["pngBase64"]
	if !ok {
		return nil, nil, fmt.Errorf("screenshot save response is missing the saved image")
	}
	var encoded string
	if err := json.Unmarshal(rawPNG, &encoded); err != nil {
		return nil, nil, fmt.Errorf("screenshot save response carried an invalid image payload")
	}
	image, err := base64.StdEncoding.DecodeString(encoded)
	if err != nil {
		return nil, nil, fmt.Errorf("decode saved screenshot image: %w", err)
	}
	if len(image) < 8 || string(image[:8]) != "\x89PNG\r\n\x1a\n" {
		return nil, nil, fmt.Errorf("desktop saved an invalid PNG screenshot")
	}
	delete(document, "pngBase64")
	metadata, err := json.Marshal(document)
	if err != nil {
		return nil, nil, fmt.Errorf("encode screenshot save metadata: %w", err)
	}
	return metadata, image, nil
}

func (c *Client) RecordingRecovery(ctx context.Context) ([]byte, error) {
	response, err := c.request(ctx, http.MethodPost, "/api/v1/recording/recovery", map[string]any{})
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

func (c *Client) ListTerminals(ctx context.Context) ([]byte, error) {
	response, err := c.request(ctx, http.MethodGet, "/api/v1/terminals", nil)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

func (c *Client) CreateTerminal(ctx context.Context, name, cwd string) ([]byte, error) {
	body := map[string]any{"name": name}
	if cwd != "" {
		body["cwd"] = cwd
	}
	response, err := c.request(ctx, http.MethodPost, "/api/v1/terminals", body)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

func (c *Client) TerminalCapture(ctx context.Context, name string) ([]byte, error) {
	response, err := c.request(ctx, http.MethodGet, "/api/v1/terminals/"+name+"/capture", nil)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

func (c *Client) TerminalSend(ctx context.Context, name, text string, enter bool) ([]byte, error) {
	response, err := c.request(ctx, http.MethodPost, "/api/v1/terminals/"+name+"/input", map[string]any{
		"text":  text,
		"enter": enter,
	})
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

// OpenURL asks the desktop session to open a new browser window on the URL.
func (c *Client) OpenURL(ctx context.Context, target string) ([]byte, error) {
	response, err := c.request(ctx, http.MethodPost, "/api/v1/apps/open", map[string]any{"url": target})
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

// Storage reads storage status (GET) or starts a preview/run cleanup job
// (POST) through the control API. Job documents stay well under the
// response bound; the desktop runs scans in the background.
func (c *Client) Storage(ctx context.Context, action string) ([]byte, error) {
	if action == "status" || action == "" {
		response, err := c.request(ctx, http.MethodGet, "/api/v1/storage", nil)
		if err != nil {
			return nil, err
		}
		defer response.Body.Close()
		if err := responseError(response); err != nil {
			return nil, err
		}
		return readLimited(response.Body, maxResponseBytes)
	}
	response, err := c.request(ctx, http.MethodPost, "/api/v1/storage", map[string]any{"action": action})
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

func (c *Client) DestroyTerminal(ctx context.Context, name string) ([]byte, error) {
	response, err := c.request(ctx, http.MethodPost, "/api/v1/terminals/"+name+"/destroy", map[string]any{})
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return nil, err
	}
	return readLimited(response.Body, maxResponseBytes)
}

func (c *Client) doJSON(ctx context.Context, method, path string, body, destination any) error {
	response, err := c.request(ctx, method, path, body)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	if err := responseError(response); err != nil {
		return err
	}
	if destination == nil || response.StatusCode == http.StatusNoContent {
		_, _ = io.Copy(io.Discard, io.LimitReader(response.Body, maxResponseBytes))
		return nil
	}
	decoder := json.NewDecoder(io.LimitReader(response.Body, maxResponseBytes+1))
	if err := decoder.Decode(destination); err != nil {
		return fmt.Errorf("decode VirDes response: %w", err)
	}
	return nil
}

func (c *Client) request(ctx context.Context, method, path string, body any) (*http.Response, error) {
	var reader io.Reader
	if body != nil {
		encoded, err := json.Marshal(body)
		if err != nil {
			return nil, fmt.Errorf("encode VirDes request: %w", err)
		}
		reader = bytes.NewReader(encoded)
	}
	request, err := http.NewRequestWithContext(ctx, method, c.baseURL+path, reader)
	if err != nil {
		return nil, fmt.Errorf("build VirDes request: %w", err)
	}
	request.Header.Set("Authorization", "Bearer "+c.token)
	request.Header.Set("Accept", "application/json, image/png")
	if body != nil {
		request.Header.Set("Content-Type", "application/json")
	}
	response, err := c.http.Do(request)
	if err != nil {
		return nil, fmt.Errorf("call VirDes desktop: %w", err)
	}
	return response, nil
}

func responseError(response *http.Response) error {
	if response.StatusCode >= 200 && response.StatusCode < 300 {
		return nil
	}
	document := struct {
		Error struct {
			Code    string `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
	}{}
	_ = json.NewDecoder(io.LimitReader(response.Body, 64<<10)).Decode(&document)
	if document.Error.Code == "" {
		document.Error.Code = "HTTP_ERROR"
	}
	if document.Error.Message == "" {
		document.Error.Message = response.Status
	}
	return &APIError{Status: response.StatusCode, Code: document.Error.Code, Message: document.Error.Message}
}

func readLimited(reader io.Reader, limit int64) ([]byte, error) {
	data, err := io.ReadAll(io.LimitReader(reader, limit+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > limit {
		return nil, fmt.Errorf("VirDes response exceeds %d bytes", limit)
	}
	return data, nil
}
