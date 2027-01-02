package computer

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

const (
	maxBatchActions = 60
	defaultSettleMS = 500
	maxSettleMS     = 5000
	// The MCP listener drops a response after two minutes. A batch is refused
	// when its estimate passes the first limit, and stopped at the second.
	maxBatchEstimate = 90 * time.Second
	maxBatchRun      = 100 * time.Second
)

var batchActions = []string{
	"mouse_move", "left_click", "right_click", "middle_click", "double_click", "triple_click",
	"left_click_drag", "left_mouse_down", "left_mouse_up", "type", "key", "hold_key", "scroll", "wait",
}

// batchVirDes keeps one lease for a whole batch: only the first input claims
// it. A human who takes control and hands it back between two actions would
// otherwise go unnoticed, and the rest of the batch would hit a changed screen.
type batchVirDes struct {
	VirDes
	claimed    bool
	buttonDown bool
}

func (r *batchVirDes) Apply(ctx context.Context, agentID string, actions []virdes.Action) error {
	for _, action := range actions {
		if action.Type == "button" {
			r.buttonDown = action.State == "down"
		}
	}
	if r.claimed {
		return r.VirDes.Continue(ctx, agentID, actions)
	}
	if err := r.VirDes.Apply(ctx, agentID, actions); err != nil {
		return err
	}
	r.claimed = true
	return nil
}

// executeBatch runs actions in order, stops at the first failure, and returns
// the screen as it is afterwards.
func (s *Service) executeBatch(ctx context.Context, input Input) (Result, error) {
	settle := defaultSettleMS
	if input.SettleMS != nil {
		settle = *input.SettleMS
	}
	if settle < 0 || settle > maxSettleMS {
		return Result{}, fmt.Errorf("settle_ms must be between 0 and %d", maxSettleMS)
	}
	pace, err := s.virdes.Pace(ctx)
	if err != nil {
		return Result{}, err
	}
	if err := s.checkBatch(ctx, input, settle, pace); err != nil {
		return Result{}, err
	}

	batch := &batchVirDes{VirDes: s.virdes}
	runner := &Service{virdes: batch, agentID: s.agentID, pace: pace, display: s.display}
	runCtx, cancel := context.WithTimeout(ctx, maxBatchRun)
	defer cancel()
	total := len(input.Actions)
	var done []string
	for index, action := range input.Actions {
		result, err := runner.Execute(runCtx, action)
		if err == nil {
			done = append(done, fmt.Sprintf("%d. %s", index+1, result.Text))
			continue
		}
		if ctx.Err() != nil {
			return Result{}, ctx.Err()
		}
		var apiErr *virdes.APIError
		// A 409 is a takeover only when control changed hands. DISPLAY_CHANGED
		// means the screen turned under the batch: an ordinary failure that
		// releases held buttons, shows the API's message, and adds a screenshot.
		preempted := errors.As(err, &apiErr) && apiErr.Status == http.StatusConflict &&
			apiErr.Code != "DISPLAY_CHANGED"
		if batch.buttonDown && !preempted {
			// The desktop releases what a failed input held, but not a button
			// from an earlier action of this batch.
			_ = batch.Apply(ctx, s.agentID, []virdes.Action{{Type: "button", Button: "left", State: "up"}})
		}
		var text strings.Builder
		switch {
		case preempted:
			fmt.Fprintf(&text, "Stopped at action %d of %d (%s): someone else has control now. Held keys and buttons were released. Call wait_for_idle, then take a new screenshot before you continue.", index+1, total, action.Action)
		case errors.Is(err, context.DeadlineExceeded):
			fmt.Fprintf(&text, "Stopped at action %d of %d (%s): the batch reached its limit of %.0f seconds.", index+1, total, action.Action, maxBatchRun.Seconds())
		default:
			fmt.Fprintf(&text, "Action %d of %d (%s) failed: %s.", index+1, total, action.Action, strings.TrimSuffix(err.Error(), "."))
		}
		if skipped := total - index - 1; skipped > 0 {
			fmt.Fprintf(&text, " %d later %s did not run.", skipped, plural(skipped, "action", "actions"))
		}
		if len(done) > 0 {
			text.WriteString("\nDone before that:\n" + strings.Join(done, "\n"))
		}
		failed := Result{Text: text.String(), Failed: true}
		if input.wantsScreenshot() && !preempted {
			s.observeDisplay(ctx)
			if png, err := s.virdes.Screenshot(ctx); err == nil {
				failed.Image, failed.MIMEType = png, "image/png"
			}
		}
		return failed, nil
	}

	result := Result{Text: strings.Join(done, "\n")}
	if !input.wantsScreenshot() {
		return result, nil
	}
	if settle > 0 {
		// Every action ran, so a takeover here only means a newer screen.
		select {
		case <-ctx.Done():
			return Result{}, ctx.Err()
		case <-time.After(time.Duration(settle) * time.Millisecond):
		}
	}
	s.observeDisplay(ctx)
	png, err := s.virdes.Screenshot(ctx)
	if err != nil {
		result.Text += fmt.Sprintf("\nAll actions ran, but the screenshot failed: %v.", err)
		return result, nil
	}
	result.Text += "\nThe screenshot shows the desktop after the last action."
	result.Image, result.MIMEType = png, "image/png"
	return result, nil
}

func (i Input) wantsScreenshot() bool {
	return i.Screenshot == nil || *i.Screenshot
}

// hasActionFields reports whether a field that belongs to one action is set.
func (i Input) hasActionFields() bool {
	return i.Action != "" || len(i.Coordinate) > 0 || len(i.StartCoordinate) > 0 || i.Text != "" || i.Key != "" ||
		i.Duration != 0 || i.ScrollDirection != "" || i.ScrollAmount != 0 || i.SavePath != "" || i.URL != "" ||
		i.Ref != "" || i.StartRef != "" || i.Orientation != ""
}

// checkBatch refuses the whole batch before anything runs. It plays the actions
// against a rehearsal desktop, so the rules are those of the real run.
func (s *Service) checkBatch(ctx context.Context, input Input, settle int, pace virdes.Pace) error {
	if input.hasActionFields() {
		return errors.New("pass either action or actions, not both; put coordinate, text, key, and the like inside each item of actions")
	}
	if len(input.Actions) > maxBatchActions {
		return fmt.Errorf("actions must contain between 1 and %d items", maxBatchActions)
	}
	state, err := s.virdes.ControlState(ctx)
	if err != nil {
		return err
	}
	cursor, err := s.virdes.Cursor(ctx)
	if err != nil {
		return err
	}
	desktop := &rehearsal{cursor: cursor, live: s.virdes}
	if desktop.width, desktop.height, err = displaySize(state); err != nil {
		return err
	}
	runner := &Service{virdes: desktop, agentID: s.agentID, pace: pace, display: s.display}
	for index, action := range input.Actions {
		err := batchable(action)
		if err == nil {
			_, err = runner.Execute(ctx, action)
		}
		if err != nil {
			return fmt.Errorf("nothing ran: action %d of %d (%s): %w", index+1, len(input.Actions), action.Action, err)
		}
	}
	estimate := desktop.elapsed + time.Duration(settle)*time.Millisecond
	if estimate > maxBatchEstimate {
		return fmt.Errorf("nothing ran: this batch would take about %.0f seconds and the limit is %.0f; split it", estimate.Seconds(), maxBatchEstimate.Seconds())
	}
	return nil
}

func batchable(input Input) error {
	if !slices.Contains(batchActions, input.Action) {
		return fmt.Errorf("not possible inside actions; use one of %s", strings.Join(batchActions, ", "))
	}
	if len(input.Actions) > 0 || input.Screenshot != nil || input.SettleMS != nil {
		return errors.New("actions, screenshot, and settle_ms belong next to the list, not inside it")
	}
	return nil
}

// rehearsal accepts input without doing anything. It tracks the pointer and the
// time, and knows the edges of the screen. Refs still resolve against the live
// desktop, so one stale ref stops the list before anything runs; the real run
// resolves every ref again when it gets there.
type rehearsal struct {
	VirDes               // nil: a batch action never needs more than Apply, Cursor, and ResolveUI
	live          VirDes // only ResolveUI is used, for real ref validation
	cursor        virdes.CursorPosition
	width, height int
	elapsed       time.Duration
}

func (r *rehearsal) ResolveUI(ctx context.Context, ref string) (virdes.UIElement, error) {
	return r.live.ResolveUI(ctx, ref)
}

// Measured cost of one xdotool process, rounded up.
const inputOverhead = 20 * time.Millisecond

func (r *rehearsal) Cursor(context.Context) (virdes.CursorPosition, error) {
	return r.cursor, nil
}

func (r *rehearsal) Apply(_ context.Context, _ string, actions []virdes.Action) error {
	for _, action := range actions {
		r.elapsed += inputOverhead + time.Duration(action.DurationMS)*time.Millisecond +
			time.Duration(utf8.RuneCountInString(action.Text)*action.DelayMS)*time.Millisecond
		if action.Type != "move" {
			continue
		}
		if action.X >= r.width || action.Y >= r.height {
			return fmt.Errorf("[%d, %d] is outside the %dx%d desktop", action.X, action.Y, r.width, r.height)
		}
		r.cursor.X, r.cursor.Y = action.X, action.Y
	}
	return nil
}

func displaySize(state []byte) (int, int, error) {
	var document struct {
		Display struct {
			Width  int `json:"width"`
			Height int `json:"height"`
		} `json:"display"`
	}
	if err := json.Unmarshal(state, &document); err != nil {
		return 0, 0, fmt.Errorf("parse display size: %w", err)
	}
	if document.Display.Width < 1 || document.Display.Height < 1 {
		return 0, 0, errors.New("desktop did not report its display size")
	}
	return document.Display.Width, document.Display.Height, nil
}

func plural(count int, one, many string) string {
	if count == 1 {
		return one
	}
	return many
}
