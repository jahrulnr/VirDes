package computer

import (
	"context"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
)

// uiOutline is the wire shape POST /api/v1/ui/observe returns: the compact
// element outline plus the snapshot number refs are minted under.
type uiOutline struct {
	Snapshot  int  `json:"snapshot"`
	Truncated bool `json:"truncated"`
	Windows   []struct {
		Title  string `json:"title"`
		App    string `json:"app"`
		Active bool   `json:"active"`
		Bounds struct {
			X      int `json:"x"`
			Y      int `json:"y"`
			Width  int `json:"width"`
			Height int `json:"height"`
		} `json:"bounds"`
		Elements []struct {
			Ref    string   `json:"ref"`
			Depth  int      `json:"depth"`
			Role   string   `json:"role"`
			Name   string   `json:"name"`
			Value  string   `json:"value"`
			States []string `json:"states"`
			Bounds struct {
				X      int `json:"x"`
				Y      int `json:"y"`
				Width  int `json:"width"`
				Height int `json:"height"`
			} `json:"bounds"`
		} `json:"elements"`
	} `json:"windows"`
}

// UIInspect returns the compact ui outline and, unless asked otherwise, the
// framebuffer image that goes with it. Refs in the outline stay valid until
// the next call.
func (s *Service) UIInspect(ctx context.Context, window string, screenshot bool) (Result, error) {
	outline, err := s.virdes.ObserveUI(ctx, window)
	if err != nil {
		return Result{}, err
	}
	state, err := s.virdes.ControlState(ctx)
	if err != nil {
		return Result{}, err
	}
	s.rememberRevision(state)
	width, height, err := displaySize(state)
	if err != nil {
		return Result{}, err
	}
	text, err := formatOutline(outline, width, height, window != "")
	if err != nil {
		return Result{}, err
	}
	result := Result{Text: text}
	if screenshot {
		png, err := s.virdes.Screenshot(ctx)
		if screenIsPrivate(err) {
			return Result{}, err
		}
		if err != nil {
			result.Text += "\nThe screenshot failed: " + err.Error() + "."
		} else {
			result.Image, result.MIMEType = png, "image/png"
		}
	}
	return result, nil
}

// formatOutline renders the observe document as the text an agent reads:
// one window header per window, then one line per listed element indented by
// depth. Names, values, and the window title are quoted so page content
// cannot forge an outline line.
func formatOutline(document []byte, width, height int, oneWindow bool) (string, error) {
	var outline uiOutline
	if err := json.Unmarshal(document, &outline); err != nil {
		return "", fmt.Errorf("desktop returned invalid ui outline: %w", err)
	}
	var text strings.Builder
	fmt.Fprintf(&text, "Snapshot s%d, %dx%d pixels. Refs work until the next ui_inspect.\n\n", outline.Snapshot, width, height)
	if len(outline.Windows) == 0 {
		text.WriteString("No window with readable elements. Use the screenshot.")
		return text.String(), nil
	}
	for _, window := range outline.Windows {
		marks := make([]string, 0, 2)
		if window.App != "" {
			marks = append(marks, window.App)
		}
		if window.Active {
			marks = append(marks, "active")
		}
		fmt.Fprintf(&text, "window %s (%s) %d,%d %dx%d\n",
			strconv.Quote(window.Title), strings.Join(marks, ", "),
			window.Bounds.X, window.Bounds.Y, window.Bounds.Width, window.Bounds.Height)
		for _, element := range window.Elements {
			text.WriteString(strings.Repeat("  ", element.Depth))
			if element.Ref != "" {
				text.WriteString(element.Ref)
				text.WriteString(" ")
			}
			text.WriteString(element.Role)
			if element.Name != "" {
				text.WriteString(" ")
				text.WriteString(strconv.Quote(element.Name))
			}
			if element.Value != "" {
				text.WriteString(" value ")
				text.WriteString(strconv.Quote(element.Value))
			}
			if len(element.States) > 0 {
				text.WriteString(" ")
				text.WriteString(strings.Join(element.States, ", "))
			}
			fmt.Fprintf(&text, " %d,%d %dx%d\n",
				element.Bounds.X, element.Bounds.Y, element.Bounds.Width, element.Bounds.Height)
		}
	}
	if outline.Truncated {
		text.WriteString("The list was cut short here. ")
		if oneWindow {
			text.WriteString("Scroll, or use the screenshot, for the rest.")
		} else {
			text.WriteString("Pass window to list one window only.")
		}
	}
	return strings.TrimSuffix(text.String(), "\n"), nil
}
