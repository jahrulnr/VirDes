package computer

import (
	"context"
	"errors"
	"fmt"
	"math"
	"strings"
	"time"

	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

// askDefaultWait stays below the one-minute limit that some MCP clients put
// on a call; a longer wait is a choice of the caller, up to idleMaxWait.
const askDefaultWait = 45 * time.Second

var askPollInterval = time.Second

type AskHumanInput struct {
	Reason      string   `json:"reason,omitempty" jsonschema:"what the person should do and where, at most 300 characters; leave out to keep waiting for the open request"`
	WaitSeconds *float64 `json:"wait_seconds,omitempty" jsonschema:"how long to wait for the outcome, 0 to 110 seconds (default 45)"`
}

// AskHuman asks the person at the desktop to take over and waits a bounded
// time for what becomes of it.
func (s *Service) AskHuman(ctx context.Context, input AskHumanInput) (Result, error) {
	wait := askDefaultWait
	if input.WaitSeconds != nil {
		seconds := *input.WaitSeconds
		if math.IsNaN(seconds) || seconds < 0 || seconds > idleMaxWait.Seconds() {
			return Result{}, fmt.Errorf("wait_seconds must be between 0 and %.0f", idleMaxWait.Seconds())
		}
		wait = time.Duration(seconds * float64(time.Second))
	}
	deadline := time.Now().Add(wait)

	var state virdes.Handoff
	var err error
	if strings.TrimSpace(input.Reason) != "" {
		state, err = s.virdes.AskHuman(ctx, s.agentID, input.Reason)
	} else {
		state, err = s.virdes.Handoff(ctx)
	}
	for {
		if err != nil {
			return Result{}, err
		}
		if state.Status != "pending" && state.Status != "taken" || !time.Now().Before(deadline) {
			return handoffResult(state)
		}
		select {
		case <-ctx.Done():
			return Result{}, ctx.Err()
		case <-time.After(min(askPollInterval, time.Until(deadline))):
		}
		state, err = s.virdes.Handoff(ctx)
	}
}

func handoffResult(state virdes.Handoff) (Result, error) {
	switch state.Status {
	case "none":
		return Result{}, errors.New("there is no request yet; pass a reason")
	case "pending":
		minutes := math.Ceil(float64(state.ExpiresInMs) / float64(time.Minute.Milliseconds()))
		return Result{Text: fmt.Sprintf("pending: nobody has answered yet. The request stays open for about %.0f more minutes. Call ask_human without a reason to keep waiting.", minutes)}, nil
	case "taken":
		return Result{Text: "taken: a person has control and is working on it. Call ask_human without a reason to keep waiting."}, nil
	case "handed_back":
		text := "handed_back: the person is done and you can continue."
		if state.Note != "" {
			text += fmt.Sprintf(" Their note: %q.", state.Note)
		}
		return Result{Text: text + " The screen has changed, so look at it first."}, nil
	case "declined":
		return Result{Text: "declined: the person will not do this. Do not ask for the same again. Finish what you can without it, and say what is left."}, nil
	case "expired":
		return Result{Text: "expired: nobody answered. Finish what you can without it, and say what is left. You can ask again when the user is back."}, nil
	}
	return Result{}, fmt.Errorf("unknown request status %q", state.Status)
}
