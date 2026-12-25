package computer

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

type handoffVirDes struct {
	fakeVirDes
	asked  []string
	states []virdes.Handoff
}

func (h *handoffVirDes) AskHuman(_ context.Context, agentID, reason string) (virdes.Handoff, error) {
	h.asked = append(h.asked, agentID+": "+reason)
	return virdes.Handoff{Status: "pending", ExpiresInMs: 900_000}, nil
}

func (h *handoffVirDes) Handoff(context.Context) (virdes.Handoff, error) {
	state := h.states[0]
	if len(h.states) > 1 {
		h.states = h.states[1:]
	}
	return state, nil
}

func TestAskHumanWaitsForTheOutcome(t *testing.T) {
	askPollInterval = time.Millisecond
	t.Cleanup(func() { askPollInterval = time.Second })
	for want, end := range map[string]virdes.Handoff{
		`handed_back: the person is done and you can continue. Their note: "Use the \"test\" shop".`: {Status: "handed_back", Note: `Use the "test" shop`},
		"handed_back: the person is done and you can continue. The screen":                           {Status: "handed_back"},
		"declined:": {Status: "declined"},
		"expired:":  {Status: "expired"},
	} {
		backend := &handoffVirDes{states: []virdes.Handoff{{Status: "pending"}, {Status: "taken"}, end}}
		result, err := NewService(backend, "agent-1").AskHuman(context.Background(), AskHumanInput{Reason: "Please sign in"})
		if err != nil || !strings.HasPrefix(result.Text, want) {
			t.Errorf("text = %q, err = %v, want prefix %q", result.Text, err, want)
		}
		if len(backend.asked) != 1 || backend.asked[0] != "agent-1: Please sign in" {
			t.Errorf("asked = %v", backend.asked)
		}
	}
}

func TestAskHumanReturnsWhenTheWaitIsOver(t *testing.T) {
	none := 0.0
	backend := &handoffVirDes{states: []virdes.Handoff{{Status: "taken"}}}
	service := NewService(backend, "agent-1")
	result, err := service.AskHuman(context.Background(), AskHumanInput{Reason: "Please sign in", WaitSeconds: &none})
	if err != nil || !strings.Contains(result.Text, "about 15 more minutes") {
		t.Fatalf("result = %+v, err = %v", result, err)
	}
	result, err = service.AskHuman(context.Background(), AskHumanInput{WaitSeconds: &none})
	if err != nil || !strings.HasPrefix(result.Text, "taken:") || len(backend.asked) != 1 {
		t.Fatalf("result = %+v, err = %v, asked = %v", result, err, backend.asked)
	}
}

func TestAskHumanRejectsAnEmptyStartAndALongWait(t *testing.T) {
	long := 111.0
	service := NewService(&handoffVirDes{states: []virdes.Handoff{{Status: "none"}}}, "agent-1")
	for _, input := range []AskHumanInput{{}, {Reason: "x", WaitSeconds: &long}} {
		if _, err := service.AskHuman(context.Background(), input); err == nil {
			t.Errorf("%+v was accepted", input)
		}
	}
}
