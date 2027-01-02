package computer

import (
	"context"
	"encoding/json"
	"sync"

	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

// displayMemory is the display.revision of the screen the agent last saw. It
// is shared by every copy of Service an input call makes, so the value one
// call observes is the value the next call sends back.
type displayMemory struct {
	mu       sync.Mutex
	revision int
	seen     bool
}

// rememberRevision stores the display.revision a health document reports. A
// document without one clears the memory: with nothing reliable to send, the
// input goes out unchecked rather than against a guessed revision.
func (s *Service) rememberRevision(state []byte) {
	var document struct {
		Display struct {
			Revision *int `json:"revision"`
		} `json:"display"`
	}
	if json.Unmarshal(state, &document) != nil || document.Display.Revision == nil {
		s.setDisplayRevision(0, false)
		return
	}
	s.setDisplayRevision(*document.Display.Revision, true)
}

// rememberDisplayRevision stores the revision a display turn answered with.
func (s *Service) rememberDisplayRevision(revision int) {
	s.setDisplayRevision(revision, true)
}

func (s *Service) setDisplayRevision(revision int, seen bool) {
	if s.display == nil {
		return
	}
	s.display.mu.Lock()
	defer s.display.mu.Unlock()
	s.display.revision = revision
	s.display.seen = seen
}

// rememberedRevision reports the revision to send with a coordinate input, or
// false when nothing has been seen yet.
func (s *Service) rememberedRevision() (int, bool) {
	if s.display == nil {
		return 0, false
	}
	s.display.mu.Lock()
	defer s.display.mu.Unlock()
	return s.display.revision, s.display.seen
}

// inputCtx attaches the remembered display revision when the input aimed at
// pixels, so the desktop refuses the batch if the screen has turned since the
// agent last saw it. A ref target resolves live and carries no revision.
func (s *Service) inputCtx(ctx context.Context, input Input) context.Context {
	if len(input.Coordinate) == 0 && len(input.StartCoordinate) == 0 {
		return ctx
	}
	revision, ok := s.rememberedRevision()
	if !ok {
		return ctx
	}
	return virdes.WithDisplayRevision(ctx, revision)
}

// observeDisplay refreshes the remembered revision from health before a
// capture. It is best-effort: a health hiccup must not cost the agent the
// screenshot it asked for, and a stale revision only ever causes a refusal
// the agent can recover from by looking again.
func (s *Service) observeDisplay(ctx context.Context) {
	state, err := s.virdes.ControlState(ctx)
	if err != nil {
		return
	}
	s.rememberRevision(state)
}
