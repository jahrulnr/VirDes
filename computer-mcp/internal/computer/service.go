package computer

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

const (
	moveStepPixels = 40
	// A drag has two button transitions in addition to its move/wait path;
	// keeping 24 moves leaves the generated action batch below the 50-item API cap.
	maxDragSteps = 24
)

type VirDes interface {
	Pace(context.Context) (virdes.Pace, error)
	Apply(context.Context, string, []virdes.Action) error
	Continue(context.Context, string, []virdes.Action) error
	Heartbeat(context.Context, string) error
	Screenshot(context.Context) ([]byte, error)
	SaveScreenshot(context.Context, string) ([]byte, []byte, error)
	Evidence(context.Context) ([]byte, error)
	AskHuman(context.Context, string, string) (virdes.Handoff, error)
	Handoff(context.Context) (virdes.Handoff, error)
	ObserveUI(context.Context, string) ([]byte, error)
	ResolveUI(context.Context, string) (virdes.UIElement, error)
	Cursor(context.Context) (virdes.CursorPosition, error)
	Release(context.Context, string) error
	ControlState(context.Context) ([]byte, error)
	StartRecording(context.Context) ([]byte, error)
	StopRecording(context.Context, bool, bool) ([]byte, error)
	RenderRecording(context.Context, string, bool) ([]byte, error)
	ReviewRecording(context.Context, string) ([]byte, error)
	RecordingState(context.Context) ([]byte, error)
	RecordingRecovery(context.Context) ([]byte, error)
	ListTerminals(context.Context) ([]byte, error)
	CreateTerminal(context.Context, string, string) ([]byte, error)
	TerminalCapture(context.Context, string) ([]byte, error)
	TerminalSend(context.Context, string, string, bool) ([]byte, error)
	DestroyTerminal(context.Context, string) ([]byte, error)
	OpenURL(context.Context, string) ([]byte, error)
	Storage(context.Context, string) ([]byte, error)
	SetDisplay(context.Context, string, string) (virdes.DisplayState, error)
}

type RecordInput struct {
	Mode       string `json:"mode" jsonschema:"required,START_RECORDING, SAVE_RECORDING, DISCARD_RECORDING, RENDER_STATUS, LIST, REVIEW, RENDER_AGAIN, or RECOVERY"`
	Name       string `json:"name,omitempty" jsonschema:"for REVIEW and RENDER_AGAIN: file name of the recording, such as virdes-20261224-120000.mp4; defaults to the newest"`
	KeepPauses bool   `json:"keep_pauses,omitempty" jsonschema:"for SAVE_RECORDING and RENDER_AGAIN: keep pauses in which nothing happens"`
}

type TerminalInput struct {
	Action string `json:"action" jsonschema:"required,list, create, capture, send, or destroy"`
	Name   string `json:"name,omitempty" jsonschema:"terminal session name"`
	Text   string `json:"text,omitempty" jsonschema:"text to send for send action; may be empty when enter is true"`
	Cwd    string `json:"cwd,omitempty" jsonschema:"working directory for create action"`
	Enter  *bool  `json:"enter,omitempty" jsonschema:"press Enter after send action; default true"`
}

type StorageInput struct {
	Action string `json:"action,omitempty" jsonschema:"status, preview, or run"`
}

type Input struct {
	Action          string  `json:"action,omitempty" jsonschema:"one GUI action to perform"`
	Coordinate      []int   `json:"coordinate,omitempty" jsonschema:"optional target [x,y] in desktop pixels; omit to act at the current pointer"`
	StartCoordinate []int   `json:"start_coordinate,omitempty" jsonschema:"drag start [x,y] in desktop pixels"`
	Ref             string  `json:"ref,omitempty" jsonschema:"ui_inspect element ref such as s412e7; replaces coordinate for pointer actions"`
	StartRef        string  `json:"start_ref,omitempty" jsonschema:"ui_inspect ref for the drag start; replaces start_coordinate"`
	Text            string  `json:"text,omitempty" jsonschema:"text to type at the focused control"`
	Key             string  `json:"key,omitempty" jsonschema:"key or plus-separated key combination such as ctrl+l"`
	Duration        float64 `json:"duration,omitempty" jsonschema:"in seconds; wait uses 0-10, wait_for_idle uses 0-110 (default 30)"`
	ScrollDirection string  `json:"scroll_direction,omitempty" jsonschema:"up, down, left, or right"`
	ScrollAmount    int     `json:"scroll_amount,omitempty" jsonschema:"scroll detents from 1 to 10"`
	SavePath        string  `json:"save_path,omitempty" jsonschema:"for screenshot: file name such as result.png, kept as evidence with a downloadPath; or an absolute .png path in the desktop"`
	URL             string  `json:"url,omitempty" jsonschema:"http or https URL for open_url; opens a new Chromium window on it inside the desktop session"`
	Orientation     string  `json:"orientation,omitempty" jsonschema:"for set_orientation: portrait or landscape"`

	Actions    []Input `json:"actions,omitempty" jsonschema:"several actions to run in order, instead of action"`
	SettleMS   *int    `json:"settle_ms,omitempty" jsonschema:"with actions: milliseconds to wait before the screenshot"`
	Screenshot *bool   `json:"screenshot,omitempty" jsonschema:"with actions: return a screenshot at the end, default true"`
}

type Result struct {
	Text     string
	Image    []byte
	MIMEType string
	// Failed marks a result that reports a failure and still has content to
	// show, such as the screen on which a batch stopped.
	Failed bool
}

type Service struct {
	virdes  VirDes
	agentID string
	// pace is set on the copy of the service that runs one input call.
	pace virdes.Pace
	// display is shared by every copy of the service so the revision the agent
	// last saw survives the per-call copies.
	display *displayMemory
}

func NewService(backend VirDes, agentID string) *Service {
	return &Service{virdes: backend, agentID: agentID, display: &displayMemory{}}
}

func (s *Service) Execute(ctx context.Context, input Input) (Result, error) {
	if len(input.Actions) > 0 {
		return s.executeBatch(ctx, input)
	}
	if err := checkRefs(input); err != nil {
		return Result{}, err
	}
	if s.pace == (virdes.Pace{}) && slices.Contains(batchActions, input.Action) {
		pace, err := s.virdes.Pace(ctx)
		if err != nil {
			return Result{}, err
		}
		s = &Service{virdes: s.virdes, agentID: s.agentID, pace: pace, display: s.display}
	}
	switch input.Action {
	case "":
		return Result{}, fmt.Errorf("pass action for one step, or actions with 1 to %d steps", maxBatchActions)
	case "screenshot":
		s.observeDisplay(ctx)
		if input.SavePath != "" {
			// One capture serves the MCP image and the file: relaying the saved
			// bytes back keeps the observation identical to what hit the disk.
			data, png, err := s.virdes.SaveScreenshot(ctx, input.SavePath)
			if err != nil {
				return Result{}, err
			}
			return Result{Text: "Screenshot saved to " + input.SavePath + ". " + string(data), Image: png, MIMEType: "image/png"}, nil
		}
		png, err := s.virdes.Screenshot(ctx)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: "Current desktop screenshot.", Image: png, MIMEType: "image/png"}, nil
	case "set_orientation":
		if input.Orientation != "portrait" && input.Orientation != "landscape" {
			return Result{}, fmt.Errorf("orientation must be portrait or landscape")
		}
		state, err := s.virdes.SetDisplay(ctx, input.Orientation, s.agentID)
		if err != nil {
			return Result{}, err
		}
		s.rememberDisplayRevision(state.Revision)
		result := Result{Text: fmt.Sprintf("The screen is now %dx%d (%s). Coordinates from before are no longer valid.", state.Width, state.Height, state.Orientation)}
		png, err := s.virdes.Screenshot(ctx)
		if screenIsPrivate(err) {
			return Result{}, err
		}
		if err != nil {
			result.Text += " The screenshot failed: " + err.Error() + "."
		} else {
			result.Image, result.MIMEType = png, "image/png"
		}
		return result, nil
	case "cursor_position":
		position, err := s.virdes.Cursor(ctx)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: fmt.Sprintf("Cursor position: (%d, %d).", position.X, position.Y)}, nil
	case "mouse_move":
		actions, target, element, err := s.pointerPath(ctx, input, "coordinate", true)
		if err != nil {
			return Result{}, err
		}
		if len(actions) > 0 {
			if err := s.virdes.Apply(s.inputCtx(ctx, input), s.agentID, actions); err != nil {
				return Result{}, err
			}
		}
		if element != nil {
			return Result{Text: fmt.Sprintf("Mouse moved to %s at (%d, %d).%s", describeElement(element), target[0], target[1], movedNote(element))}, nil
		}
		return Result{Text: fmt.Sprintf("Mouse moved to (%d, %d).", target[0], target[1])}, nil
	case "left_click", "right_click", "middle_click", "double_click", "triple_click":
		return s.click(ctx, input)
	case "left_click_drag":
		start, startElement, err := s.dragPoint(ctx, input.StartCoordinate, input.StartRef, "start_coordinate")
		if err != nil {
			return Result{}, err
		}
		end, endElement, err := s.dragPoint(ctx, input.Coordinate, input.Ref, "coordinate")
		if err != nil {
			return Result{}, err
		}
		actions, err := s.smoothDrag(ctx, start[0], start[1], end[0], end[1])
		if err != nil {
			return Result{}, err
		}
		if err := s.virdes.Apply(s.inputCtx(ctx, input), s.agentID, actions); err != nil {
			return Result{}, err
		}
		if startElement != nil || endElement != nil {
			return Result{Text: fmt.Sprintf("Dragged from %s to %s.%s", dragEnd(start, startElement), dragEnd(end, endElement), movedNoteAny(startElement, endElement))}, nil
		}
		return Result{Text: fmt.Sprintf("Dragged from (%d, %d) to (%d, %d).", start[0], start[1], end[0], end[1])}, nil
	case "left_mouse_down", "left_mouse_up":
		state := strings.TrimPrefix(input.Action, "left_mouse_")
		actions, target, element, err := s.pointerPath(ctx, input, "coordinate", false)
		if err != nil {
			return Result{}, err
		}
		actions = append(actions, virdes.Action{Type: "button", Button: "left", State: state})
		if err := s.virdes.Apply(s.inputCtx(ctx, input), s.agentID, actions); err != nil {
			return Result{}, err
		}
		if element != nil {
			return Result{Text: fmt.Sprintf("Left mouse button %s on %s at (%d, %d).%s", state, describeElement(element), target[0], target[1], movedNote(element))}, nil
		}
		if target != nil {
			return Result{Text: fmt.Sprintf("Left mouse button %s at (%d, %d).", state, target[0], target[1])}, nil
		}
		return Result{Text: "Left mouse button " + state + " at the current pointer."}, nil
	case "type":
		if input.Text == "" || utf8.RuneCountInString(input.Text) > 4096 {
			return Result{}, fmt.Errorf("text must contain between 1 and 4096 characters")
		}
		var element *virdes.UIElement
		if input.Ref != "" {
			resolved, err := s.virdes.ResolveUI(ctx, input.Ref)
			if err != nil {
				return Result{}, err
			}
			element = &resolved
			// Same click plus settle a left_click produces, then the text.
			actions, err := s.smoothMove(ctx, element.X, element.Y)
			if err != nil {
				return Result{}, err
			}
			actions = append(actions,
				virdes.Action{Type: "click", Button: "left", Count: 1},
				virdes.Action{Type: "wait", DurationMS: s.pace.SettleMS},
			)
			if err := s.virdes.Apply(ctx, s.agentID, actions); err != nil {
				return Result{}, err
			}
		}
		if err := s.streamText(ctx, input.Text); err != nil {
			return Result{}, err
		}
		if element != nil {
			return Result{Text: fmt.Sprintf("Typed %d characters into %s.%s", utf8.RuneCountInString(input.Text), describeElement(element), movedNote(element))}, nil
		}
		return Result{Text: fmt.Sprintf("Typed %d characters.", utf8.RuneCountInString(input.Text))}, nil
	case "key":
		keys, err := keys(input.Key)
		if err != nil {
			return Result{}, err
		}
		if err := s.virdes.Apply(ctx, s.agentID, []virdes.Action{
			{Type: "key", Keys: keys},
			{Type: "wait", DurationMS: s.pace.SettleMS},
		}); err != nil {
			return Result{}, err
		}
		return Result{Text: "Pressed " + strings.Join(keys, "+") + "."}, nil
	case "hold_key":
		parsed, err := keys(input.Key)
		if err != nil || len(parsed) != 1 {
			return Result{}, fmt.Errorf("hold_key requires one valid key name")
		}
		duration, err := durationMS(input.Duration)
		if err != nil {
			return Result{}, err
		}
		if err := s.virdes.Apply(ctx, s.agentID, []virdes.Action{{Type: "hold_key", Key: parsed[0], DurationMS: duration}}); err != nil {
			return Result{}, err
		}
		return Result{Text: fmt.Sprintf("Held %s for %.3f seconds.", parsed[0], input.Duration)}, nil
	case "scroll":
		return s.scroll(ctx, input)
	case "wait":
		if input.Duration == 0 {
			return Result{Text: "Waited 0.000 seconds."}, nil
		}
		duration, err := durationMS(input.Duration)
		if err != nil {
			return Result{}, err
		}
		if err := s.virdes.Apply(ctx, s.agentID, []virdes.Action{{Type: "wait", DurationMS: duration}}); err != nil {
			return Result{}, err
		}
		return Result{Text: fmt.Sprintf("Waited %.3f seconds.", input.Duration)}, nil
	case "wait_for_idle":
		return s.waitForIdle(ctx, input.Duration)
	case "open_url":
		if input.URL == "" {
			return Result{}, fmt.Errorf("open_url requires a url")
		}
		data, err := s.virdes.OpenURL(ctx, input.URL)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: "Opened desktop browser window. " + string(data)}, nil
	case "release_control":
		if err := s.virdes.Release(ctx, s.agentID); err != nil {
			return Result{}, err
		}
		return Result{Text: "Agent control released."}, nil
	default:
		return Result{}, fmt.Errorf("unsupported computer action %q", input.Action)
	}
}

func (s *Service) RuntimeStatus(ctx context.Context) (json.RawMessage, error) {
	data, err := s.virdes.ControlState(ctx)
	if err != nil {
		return nil, err
	}
	if !json.Valid(data) {
		return nil, fmt.Errorf("desktop returned invalid runtime JSON")
	}
	return data, nil
}

// workingRules travels with desktop_info because some clients list plugin
// skills without loading them, while agents reliably make this first call. It
// is a digest; the skills stay the full source.
var workingRules = []string{
	"Each project lives in one folder, ~/workspace/<project>. Edit an existing app in place; never make -copy, -v2, or .bak versions.",
	"In ~/workspace/host-project, uncommitted changes belong to the user: keep them, and commit only when asked.",
	"Throwaway files, including server logs, go in ~/scratch, not /tmp; results for the user go in ~/artifacts/<project>. Install tools with virdes-install in terminal.",
	"At a login, CAPTCHA, payment, or a choice only the user can make, call ask_human with a short reason. Never ask for a password in chat.",
	"Before your final answer, stop the dev servers you started, destroy the terminal sessions you created, delete your files in ~/scratch, and call computer release_control. Leave an app running only when the user asked for that.",
	"Asked for a demo, showcase, or walkthrough video of an app? Record the real app in this desktop with record_screen, and first read the app-demo skill, also at ~/.agents/skills/app-demo/SKILL.md in this desktop (read it through terminal).",
	"Full rules: the virtual-desktop skill, also at ~/.agents/skills/virtual-desktop/SKILL.md in this desktop (read it through terminal).",
}

// screenIsPrivate reports whether the desktop refused a look because a person
// has control.
func screenIsPrivate(err error) bool {
	var apiErr *virdes.APIError
	return errors.As(err, &apiErr) && apiErr.Code == "OBSERVATION_PAUSED"
}

func (s *Service) DesktopInfo(ctx context.Context) (json.RawMessage, error) {
	state, err := s.virdes.ControlState(ctx)
	if err != nil {
		return nil, err
	}
	s.rememberRevision(state)
	var document map[string]any
	if err := json.Unmarshal(state, &document); err != nil {
		return nil, fmt.Errorf("desktop returned invalid runtime JSON")
	}
	cursor, err := s.virdes.Cursor(ctx)
	switch {
	case screenIsPrivate(err):
		document["screenPrivate"] = "A person has control. You cannot see the screen or act until they finish; call computer wait_for_idle."
	case err != nil:
		return nil, err
	default:
		document["cursor"] = map[string]any{
			"x":      cursor.X,
			"y":      cursor.Y,
			"screen": cursor.Screen,
			"window": cursor.Window,
		}
	}
	document["workingRules"] = workingRules
	combined, err := json.Marshal(document)
	if err != nil {
		return nil, fmt.Errorf("encode desktop info: %w", err)
	}
	return combined, nil
}

// saveRenderWait bounds how long a SAVE_RECORDING call waits for the
// background showcase render before returning a pollable "rendering" status.
// It stays comfortably below the MCP listener write timeout and typical MCP
// client deadlines; longer renders are followed up via RENDER_STATUS.
var saveRenderWait = 80 * time.Second

var saveRenderPoll = 2 * time.Second

type renderJob struct {
	Status          string `json:"status"`
	Path            string `json:"path,omitempty"`
	DownloadPath    string `json:"downloadPath,omitempty"`
	RawPath         string `json:"rawPath,omitempty"`
	SizeBytes       int64  `json:"sizeBytes,omitempty"`
	DurationMs      int64  `json:"durationMs,omitempty"`
	VideoDurationMs int64  `json:"videoDurationMs,omitempty"`
	SkippedMs       int64  `json:"skippedMs,omitempty"`
	Error           string `json:"error,omitempty"`
}

func (s *Service) RecordScreen(ctx context.Context, input RecordInput) (Result, error) {
	switch input.Mode {
	case "START_RECORDING":
		data, err := s.virdes.StartRecording(ctx)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: "Screen recording started. " + string(data)}, nil
	case "SAVE_RECORDING":
		data, err := s.virdes.StopRecording(ctx, false, input.KeepPauses)
		if err != nil {
			// A repeated save after the capture already stopped reports the
			// tracked render instead of a bare conflict.
			var apiErr *virdes.APIError
			if errors.As(err, &apiErr) && apiErr.Status == http.StatusConflict {
				if result, ok := s.lastRenderResult(ctx); ok {
					return result, nil
				}
			}
			return Result{}, err
		}
		status, err := stopStatus(data)
		if err != nil {
			return Result{}, err
		}
		if status == "rendering" {
			return s.awaitRender(ctx, data)
		}
		return Result{Text: "Screen recording saved. " + string(data)}, nil
	case "DISCARD_RECORDING":
		data, err := s.virdes.StopRecording(ctx, true, false)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: "Screen recording discarded. " + string(data)}, nil
	case "RENDER_AGAIN":
		data, err := s.virdes.RenderRecording(ctx, recordingName(input.Name), input.KeepPauses)
		if err != nil {
			return Result{}, err
		}
		status, err := stopStatus(data)
		if err != nil {
			return Result{}, err
		}
		if status == "rendering" {
			return s.awaitRender(ctx, data)
		}
		return Result{Text: "Screen recording saved. " + string(data)}, nil
	case "REVIEW":
		sheet, err := s.virdes.ReviewRecording(ctx, recordingName(input.Name))
		if err != nil {
			return Result{}, err
		}
		return Result{
			Text:     "Frames of the recording, evenly spaced, left to right and top to bottom, with their time in the video.",
			Image:    sheet,
			MIMEType: "image/jpeg",
		}, nil
	case "RENDER_STATUS":
		data, err := s.renderState(ctx)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: "Recording render status. " + data}, nil
	case "LIST":
		data, err := s.virdes.Evidence(ctx)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: "Saved recordings and screenshots, newest first. " + string(data)}, nil
	case "RECOVERY":
		data, err := s.virdes.RecordingRecovery(ctx)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: "Recording recovery info. " + string(data)}, nil
	default:
		return Result{}, fmt.Errorf("mode must be START_RECORDING, SAVE_RECORDING, DISCARD_RECORDING, RENDER_STATUS, LIST, REVIEW, RENDER_AGAIN, or RECOVERY")
	}
}

// recordingName keeps only the file name of a recording: a path prefix never
// reaches the desktop.
func recordingName(name string) string {
	return name[strings.LastIndex(name, "/")+1:]
}

func stopStatus(data []byte) (string, error) {
	var document struct {
		Status string `json:"status"`
	}
	if err := json.Unmarshal(data, &document); err != nil {
		return "", fmt.Errorf("parse recording stop response: %w", err)
	}
	return document.Status, nil
}

func renderFromState(state []byte) (*renderJob, error) {
	var document struct {
		Render *renderJob `json:"render"`
	}
	if err := json.Unmarshal(state, &document); err != nil {
		return nil, fmt.Errorf("parse recording state: %w", err)
	}
	return document.Render, nil
}

// renderState returns the recorder state document (including any render job).
func (s *Service) renderState(ctx context.Context) (string, error) {
	state, err := s.virdes.RecordingState(ctx)
	if err != nil {
		return "", err
	}
	return string(state), nil
}

func savedRenderResult(render *renderJob) Result {
	payload, err := json.Marshal(render)
	if err != nil {
		return Result{Text: "Screen recording saved. " + render.Path}
	}
	return Result{Text: "Screen recording saved. " + string(payload)}
}

// awaitRender polls the render job a bounded time so a SAVE_RECORDING call
// answers before MCP client deadlines even when the render still runs.
func (s *Service) awaitRender(ctx context.Context, stopped []byte) (Result, error) {
	deadline := time.Now().Add(saveRenderWait)
	for {
		render, err := s.currentRender(ctx)
		if err != nil {
			return Result{}, err
		}
		if result, ok := terminalRenderResult(render); ok {
			return result, nil
		}
		if time.Now().After(deadline) {
			return Result{Text: "Screen capture stopped; the render is still running in the background. Poll it with record_screen mode=RENDER_STATUS until status is saved, then download the MP4 from its downloadPath. " + string(stopped)}, nil
		}
		select {
		case <-ctx.Done():
			return Result{}, ctx.Err()
		case <-time.After(saveRenderPoll):
		}
	}
}

func (s *Service) currentRender(ctx context.Context) (*renderJob, error) {
	state, err := s.virdes.RecordingState(ctx)
	if err != nil {
		return nil, err
	}
	return renderFromState(state)
}

func terminalRenderResult(render *renderJob) (Result, bool) {
	if render == nil {
		return Result{}, false
	}
	switch render.Status {
	case "saved":
		return savedRenderResult(render), true
	case "failed":
		return Result{
			Text: "Recording render failed; the raw framebuffer capture is retained. " +
				render.Error + " Recover it with record_screen mode=RECOVERY, which reports a downloadPath.",
		}, true
	}
	return Result{}, false
}

// lastRenderResult answers a repeated SAVE_RECORDING after the capture is
// already stopped: report the tracked render when one exists.
func (s *Service) lastRenderResult(ctx context.Context) (Result, bool) {
	render, err := s.currentRender(ctx)
	if err != nil || render == nil {
		return Result{}, false
	}
	if result, ok := terminalRenderResult(render); ok {
		return result, true
	}
	payload, err := json.Marshal(render)
	if err != nil {
		return Result{}, false
	}
	return Result{Text: "Recording already stopped; render still in progress. Poll record_screen mode=RENDER_STATUS until status is saved. " + string(payload)}, true
}

// Storage reports desktop disk usage (status), previews what an age-based
// cleanup would reclaim (preview), or starts a background cleanup job (run).
// preview/run return a job document to poll via status; nothing here blocks
// on the filesystem scan.
func (s *Service) Storage(ctx context.Context, input StorageInput) (json.RawMessage, error) {
	action := input.Action
	if action == "" {
		action = "status"
	}
	if action != "status" && action != "preview" && action != "run" {
		return nil, fmt.Errorf("action must be status, preview, or run")
	}
	data, err := s.virdes.Storage(ctx, action)
	if err != nil {
		return nil, err
	}
	if !json.Valid(data) {
		return nil, fmt.Errorf("desktop returned invalid storage JSON")
	}
	return data, nil
}

func (s *Service) Terminal(ctx context.Context, input TerminalInput) (Result, error) {
	switch input.Action {
	case "list":
		data, err := s.virdes.ListTerminals(ctx)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: string(data)}, nil
	case "create":
		if input.Name == "" {
			return Result{}, fmt.Errorf("name is required for create")
		}
		data, err := s.virdes.CreateTerminal(ctx, input.Name, input.Cwd)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: string(data)}, nil
	case "capture":
		if input.Name == "" {
			return Result{}, fmt.Errorf("name is required for capture")
		}
		data, err := s.virdes.TerminalCapture(ctx, input.Name)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: string(data)}, nil
	case "send":
		enter := input.Enter == nil || *input.Enter
		if input.Name == "" || (input.Text == "" && !enter) {
			return Result{}, fmt.Errorf("send requires a name and either text or enter=true")
		}
		data, err := s.virdes.TerminalSend(ctx, input.Name, input.Text, enter)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: string(data)}, nil
	case "destroy":
		if input.Name == "" {
			return Result{}, fmt.Errorf("name is required for destroy")
		}
		data, err := s.virdes.DestroyTerminal(ctx, input.Name)
		if err != nil {
			return Result{}, err
		}
		return Result{Text: string(data)}, nil
	default:
		return Result{}, fmt.Errorf("action must be list, create, capture, send, or destroy")
	}
}

func (s *Service) click(ctx context.Context, input Input) (Result, error) {
	actions, target, element, err := s.pointerPath(ctx, input, "coordinate", false)
	if err != nil {
		return Result{}, err
	}
	button, count := "left", 1
	switch input.Action {
	case "right_click":
		button = "right"
	case "middle_click":
		button = "middle"
	case "double_click":
		count = 2
	case "triple_click":
		count = 3
	}
	actions = append(actions,
		virdes.Action{Type: "click", Button: button, Count: count},
		virdes.Action{Type: "wait", DurationMS: s.pace.SettleMS},
	)
	if err := s.virdes.Apply(s.inputCtx(ctx, input), s.agentID, actions); err != nil {
		return Result{}, err
	}
	if element != nil {
		return Result{Text: fmt.Sprintf("%s on %s at (%d, %d).%s", strings.ReplaceAll(input.Action, "_", " "), describeElement(element), target[0], target[1], movedNote(element))}, nil
	}
	if target != nil {
		return Result{Text: fmt.Sprintf("%s at (%d, %d).", strings.ReplaceAll(input.Action, "_", " "), target[0], target[1])}, nil
	}
	return Result{Text: strings.ReplaceAll(input.Action, "_", " ") + " at the current pointer."}, nil
}

func (s *Service) scroll(ctx context.Context, input Input) (Result, error) {
	if input.ScrollAmount < 1 || input.ScrollAmount > 10 {
		return Result{}, fmt.Errorf("scroll_amount must be between 1 and 10")
	}
	if input.ScrollDirection != "up" && input.ScrollDirection != "down" && input.ScrollDirection != "left" && input.ScrollDirection != "right" {
		return Result{}, fmt.Errorf("scroll_direction must be up, down, left, or right")
	}
	actions, target, element, err := s.pointerPath(ctx, input, "coordinate", false)
	if err != nil {
		return Result{}, err
	}
	actions = append(actions, virdes.Action{Type: "scroll", Direction: input.ScrollDirection, Delta: input.ScrollAmount})
	if err := s.virdes.Apply(s.inputCtx(ctx, input), s.agentID, actions); err != nil {
		return Result{}, err
	}
	if element != nil {
		return Result{Text: fmt.Sprintf("Scrolled %s by %d on %s at (%d, %d).%s", input.ScrollDirection, input.ScrollAmount, describeElement(element), target[0], target[1], movedNote(element))}, nil
	}
	if target != nil {
		return Result{Text: fmt.Sprintf("Scrolled %s by %d at (%d, %d).", input.ScrollDirection, input.ScrollAmount, target[0], target[1])}, nil
	}
	return Result{Text: fmt.Sprintf("Scrolled %s by %d at the current pointer.", input.ScrollDirection, input.ScrollAmount)}, nil
}

const (
	idlePollInterval = 1 * time.Second
	idleDefaultWait  = 30 * time.Second
	// Below the two-minute write timeout of the MCP listener.
	idleMaxWait = 110 * time.Second
)

func (s *Service) waitForIdle(ctx context.Context, durationSeconds float64) (Result, error) {
	timeout := idleDefaultWait
	if durationSeconds > 0 {
		timeout = time.Duration(math.Round(durationSeconds * float64(time.Second)))
		if timeout > idleMaxWait {
			timeout = idleMaxWait
		}
	}
	deadline := time.Now().Add(timeout)
	for {
		data, err := s.virdes.ControlState(ctx)
		if err != nil {
			return Result{}, err
		}
		owner, ownerErr := controlOwner(data)
		if ownerErr != nil {
			return Result{}, ownerErr
		}
		if owner == "none" {
			return Result{Text: "Desktop is idle; no agent or human holds the control lease."}, nil
		}
		if time.Now().After(deadline) {
			return Result{Text: fmt.Sprintf("Timed out after %.1f seconds; control owner is %q.", timeout.Seconds(), owner)}, nil
		}
		select {
		case <-ctx.Done():
			return Result{}, ctx.Err()
		case <-time.After(idlePollInterval):
		}
	}
}

func controlOwner(data []byte) (string, error) {
	var document struct {
		Control struct {
			Owner string `json:"owner"`
		} `json:"control"`
	}
	if err := json.Unmarshal(data, &document); err != nil {
		return "", fmt.Errorf("parse control state: %w", err)
	}
	return document.Control.Owner, nil
}

// refActions are the actions that can aim at an element instead of a pixel.
var refActions = []string{
	"mouse_move", "left_click", "right_click", "middle_click", "double_click", "triple_click",
	"left_click_drag", "left_mouse_down", "left_mouse_up", "scroll", "type",
}

func checkRefs(input Input) error {
	if input.Ref != "" && !slices.Contains(refActions, input.Action) {
		return fmt.Errorf("%s does not take a ref", input.Action)
	}
	if input.StartRef != "" && input.Action != "left_click_drag" {
		return fmt.Errorf("%s does not take a start_ref", input.Action)
	}
	if input.Ref != "" && len(input.Coordinate) > 0 || input.StartRef != "" && len(input.StartCoordinate) > 0 {
		return errors.New("pass coordinate or ref, not both")
	}
	return nil
}

// pointerPath resolves the action's pointer target — a ref is looked up live
// against the last ui_inspect observation, a coordinate pair is used
// directly — and returns the paced move that reaches it. A nil target means
// the action runs at the current pointer; a nil element means no ref was
// used.
func (s *Service) pointerPath(ctx context.Context, input Input, coordinateName string, required bool) ([]virdes.Action, *[2]int, *virdes.UIElement, error) {
	if input.Ref != "" {
		element, err := s.virdes.ResolveUI(ctx, input.Ref)
		if err != nil {
			return nil, nil, nil, err
		}
		point := [2]int{element.X, element.Y}
		actions, err := s.smoothMove(ctx, point[0], point[1])
		if err != nil {
			return nil, nil, nil, err
		}
		return actions, &point, &element, nil
	}
	if len(input.Coordinate) == 0 {
		if required {
			return nil, nil, nil, fmt.Errorf("%s must be a non-negative [x, y] pair", coordinateName)
		}
		return nil, nil, nil, nil
	}
	point, err := coordinate(input.Coordinate, coordinateName)
	if err != nil {
		return nil, nil, nil, err
	}
	actions, err := s.smoothMove(ctx, point[0], point[1])
	if err != nil {
		return nil, nil, nil, err
	}
	return actions, &point, nil, nil
}

// dragPoint resolves one end of a drag: start_ref/ref against the live tree
// or the matching coordinate pair.
func (s *Service) dragPoint(ctx context.Context, pair []int, ref, coordinateName string) ([2]int, *virdes.UIElement, error) {
	if ref != "" {
		element, err := s.virdes.ResolveUI(ctx, ref)
		if err != nil {
			return [2]int{}, nil, err
		}
		return [2]int{element.X, element.Y}, &element, nil
	}
	point, err := coordinate(pair, coordinateName)
	if err != nil {
		return [2]int{}, nil, err
	}
	return point, nil, nil
}

// describeElement renders an element the way the outline does:
// push button "Save".
func describeElement(element *virdes.UIElement) string {
	role := element.Role
	if role == "" {
		role = "element"
	}
	if element.Name != "" {
		return role + " " + strconv.Quote(element.Name)
	}
	return role
}

func movedNote(element *virdes.UIElement) string {
	if element != nil && element.Moved {
		return " It had moved since the observation."
	}
	return ""
}

func movedNoteAny(elements ...*virdes.UIElement) string {
	for _, element := range elements {
		if element != nil && element.Moved {
			return " It had moved since the observation."
		}
	}
	return ""
}

// dragEnd renders one drag end for the result text: bare coordinates, or the
// resolved element with its point when a ref was used.
func dragEnd(point [2]int, element *virdes.UIElement) string {
	if element == nil {
		return fmt.Sprintf("(%d, %d)", point[0], point[1])
	}
	return fmt.Sprintf("%s at (%d, %d)", describeElement(element), point[0], point[1])
}

func (s *Service) smoothMove(ctx context.Context, targetX, targetY int) ([]virdes.Action, error) {
	position, err := s.virdes.Cursor(ctx)
	if err != nil {
		return nil, err
	}
	return s.pacedMove(position.X, position.Y, targetX, targetY, s.pace.MoveSteps), nil
}

func (s *Service) smoothDrag(ctx context.Context, startX, startY, endX, endY int) ([]virdes.Action, error) {
	position, err := s.virdes.Cursor(ctx)
	if err != nil {
		return nil, err
	}
	toStart := math.Hypot(float64(startX-position.X), float64(startY-position.Y))
	whileHeld := math.Hypot(float64(endX-startX), float64(endY-startY))
	totalDistance := toStart + whileHeld
	totalSteps := int(math.Ceil(totalDistance / moveStepPixels))
	if totalSteps < 1 && (toStart >= 1 || whileHeld >= 1) {
		totalSteps = 1
	}
	if toStart >= 1 && whileHeld >= 1 && totalSteps < 2 {
		totalSteps = 2
	}
	if totalSteps > maxDragSteps {
		totalSteps = maxDragSteps
	}
	startSteps, endSteps := splitDragSteps(totalSteps, toStart, whileHeld)
	actions := make([]virdes.Action, 0, 2*totalSteps)
	actions = append(actions, s.pacedMove(position.X, position.Y, startX, startY, startSteps)...)
	actions = append(actions, virdes.Action{Type: "button", Button: "left", State: "down"})
	actions = append(actions, s.pacedMove(startX, startY, endX, endY, endSteps)...)
	actions = append(actions, virdes.Action{Type: "button", Button: "left", State: "up"})
	return actions, nil
}

func (s *Service) pacedMove(fromX, fromY, targetX, targetY, maxSteps int) []virdes.Action {
	distance := math.Hypot(float64(targetX-fromX), float64(targetY-fromY))
	if distance < 1 {
		return nil
	}
	steps := int(math.Ceil(distance / moveStepPixels))
	if steps < 1 {
		steps = 1
	}
	if steps > maxSteps {
		steps = maxSteps
	}
	actions := make([]virdes.Action, 0, steps*2-1)
	for step := 1; step <= steps; step++ {
		progress := float64(step) / float64(steps)
		// Quintic smootherstep models a gentle friction-like start and stop:
		// both velocity and acceleration approach zero at the endpoints.
		progress = frictionProgress(progress)
		x := fromX + int(math.Round(float64(targetX-fromX)*progress))
		y := fromY + int(math.Round(float64(targetY-fromY)*progress))
		actions = append(actions, virdes.Action{Type: "move", X: x, Y: y})
		if step < steps {
			actions = append(actions, virdes.Action{Type: "wait", DurationMS: s.pace.MoveDelayMS})
		}
	}
	return actions
}

func frictionProgress(progress float64) float64 {
	return progress * progress * progress * (progress*(progress*6-15) + 10)
}

func splitDragSteps(total int, firstDistance, secondDistance float64) (int, int) {
	if total < 1 {
		return 0, 0
	}
	if firstDistance < 1 {
		return 0, total
	}
	if secondDistance < 1 {
		return total, 0
	}
	first := int(math.Round(float64(total) * firstDistance / (firstDistance + secondDistance)))
	if first < 1 {
		first = 1
	}
	if first >= total {
		first = total - 1
	}
	return first, total - first
}

func (s *Service) streamText(ctx context.Context, text string) error {
	delay := s.pace.CharacterMS
	// A long text goes faster, so that it ends before the MCP call does.
	if limit := s.pace.TextMaxMS / utf8.RuneCountInString(text); delay > limit {
		delay = max(1, limit)
	}
	for _, delta := range splitTextDeltas(text, s.pace.TextChunk) {
		if err := ctx.Err(); err != nil {
			return err
		}
		if err := s.virdes.Apply(ctx, s.agentID, []virdes.Action{{
			Type:    "text",
			Text:    delta,
			DelayMS: delay,
		}}); err != nil {
			return err
		}
	}
	return nil
}

// splitTextDeltas keeps each blocking text request small enough to interrupt,
// while preferring whitespace boundaries so the viewer sees complete words.
// A single word longer than size is split at the hard limit.
func splitTextDeltas(text string, size int) []string {
	runes := []rune(text)
	if len(runes) == 0 {
		return nil
	}

	chunks := make([]string, 0, (len(runes)+size-1)/size)
	for start := 0; start < len(runes); {
		end := start + size
		if end >= len(runes) {
			end = len(runes)
		} else {
			boundary := -1
			for index := start; index < end; index++ {
				if unicode.IsSpace(runes[index]) {
					boundary = index + 1
				}
			}
			// Do not turn a leading separator into a one-character delta when
			// the following word itself reaches the hard limit.
			if boundary > start+1 {
				end = boundary
			}
		}
		chunks = append(chunks, string(runes[start:end]))
		start = end
	}
	return chunks
}

func coordinate(value []int, name string) ([2]int, error) {
	if len(value) != 2 || value[0] < 0 || value[1] < 0 {
		return [2]int{}, fmt.Errorf("%s must be a non-negative [x, y] pair", name)
	}
	return [2]int{value[0], value[1]}, nil
}

// keyAliases maps common LLM-friendly key names to canonical X11 keysyms.
var keyAliases = map[string]string{
	"enter":       "Return",
	"return":      "Return",
	"kp_enter":    "KP_Enter",
	"esc":         "Escape",
	"escape":      "Escape",
	"backspace":   "BackSpace",
	"delete":      "Delete",
	"del":         "Delete",
	"insert":      "Insert",
	"ins":         "Insert",
	"tab":         "Tab",
	"space":       "space",
	"pgup":        "Prior",
	"pageup":      "Prior",
	"prior":       "Prior",
	"pgdn":        "Next",
	"pgdown":      "Next",
	"home":        "Home",
	"end":         "End",
	"up":          "Up",
	"down":        "Down",
	"left":        "Left",
	"right":       "Right",
	"caps_lock":   "Caps_Lock",
	"capslock":    "Caps_Lock",
	"num_lock":    "Num_Lock",
	"numlock":     "Num_Lock",
	"scroll_lock": "Scroll_Lock",
	"print":       "Print",
	"printscreen": "Print",
	"prtsc":       "Print",
	"pause":       "Pause",
	"menu":        "Menu",
	"ctrl":        "ctrl",
	"alt":         "alt",
	"shift":       "shift",
	"super":       "super",
	"meta":        "super",
}

// keyModifiers are accepted in any case and passed to xdotool lowercase,
// which resolves both forms.
var keyModifiers = map[string]bool{
	"ctrl":  true,
	"alt":   true,
	"shift": true,
	"super": true,
}

// keySymbols is the allowlist of canonical keysyms verified against the
// container's xdotool build. Single alphanumeric characters are also
// valid printable keysyms and are accepted separately.
var keySymbols = map[string]bool{
	"Return": true, "KP_Enter": true, "Escape": true, "BackSpace": true,
	"Delete": true, "Insert": true, "Tab": true, "space": true,
	"Prior": true, "Next": true, "Home": true, "End": true,
	"Up": true, "Down": true, "Left": true, "Right": true,
	"Caps_Lock": true, "Num_Lock": true, "Scroll_Lock": true,
	"Print": true, "Pause": true, "Menu": true,
	"shift_r": true, "control_r": true, "alt_r": true, "super_r": true,
	"F1": true, "F2": true, "F3": true, "F4": true, "F5": true, "F6": true,
	"F7": true, "F8": true, "F9": true, "F10": true, "F11": true, "F12": true,
	"F13": true, "F14": true, "F15": true, "F16": true, "F17": true, "F18": true,
	"F19": true, "F20": true, "F21": true, "F22": true, "F23": true, "F24": true,
	"KP_Add": true, "KP_Subtract": true, "KP_Multiply": true, "KP_Divide": true,
	"KP_0": true, "KP_1": true, "KP_2": true, "KP_3": true, "KP_4": true,
	"KP_5": true, "KP_6": true, "KP_7": true, "KP_8": true, "KP_9": true,
}

// keyName resolves one plus-separated key name to a canonical keysym.
func keyName(value string) (string, error) {
	for _, character := range value {
		if !(character >= 'a' && character <= 'z') && !(character >= 'A' && character <= 'Z') && !(character >= '0' && character <= '9') && character != '_' {
			return "", fmt.Errorf("key names may contain only letters, numbers, and underscore")
		}
	}
	lowered := strings.ToLower(value)
	if keyModifiers[lowered] {
		return lowered, nil
	}
	if alias, ok := keyAliases[lowered]; ok {
		return alias, nil
	}
	for symbol := range keySymbols {
		if strings.ToLower(symbol) == lowered {
			return symbol, nil
		}
	}
	if len(value) == 1 {
		// Single characters are printable keysyms (a, L, 5).
		return value, nil
	}
	return "", fmt.Errorf("unknown key name %q; use canonical keysyms (Return, Escape, BackSpace, Up) or aliases (enter, esc, backspace, arrows)", value)
}

func keys(value string) ([]string, error) {
	if strings.TrimSpace(value) == "" {
		return nil, errors.New("key is required, for example ctrl+l or Return; text belongs to type")
	}
	parts := strings.Split(value, "+")
	if len(parts) < 1 || len(parts) > 5 {
		return nil, fmt.Errorf("key must contain between 1 and 5 plus-separated names")
	}
	for index, part := range parts {
		part = strings.TrimSpace(part)
		if part == "" {
			return nil, fmt.Errorf("key contains an empty name")
		}
		resolved, err := keyName(part)
		if err != nil {
			return nil, err
		}
		if len(parts) > 1 && len(resolved) == 1 {
			// In a chord a single uppercase letter means its base key:
			// ctrl+L should act as ctrl+l, not ctrl+shift+l. The shifted
			// keysym remains expressible as ctrl+shift+l.
			resolved = strings.ToLower(resolved)
		}
		parts[index] = resolved
	}
	return parts, nil
}

func durationMS(seconds float64) (int, error) {
	if seconds <= 0 || seconds > 10 {
		return 0, fmt.Errorf("duration must be greater than 0 and at most 10 seconds")
	}
	return int(math.Round(seconds * 1000)), nil
}
