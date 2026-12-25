package launcher

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"time"
)

// busy says why a desktop should not be stopped now, or nothing.
func busy(ctx context.Context, desktop Desktop) (string, error) {
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, desktop.Screen+"/api/v1/health", nil)
	if err != nil {
		return "", err
	}
	response, err := http.DefaultClient.Do(request)
	if err != nil {
		return "", err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return "", fmt.Errorf("the desktop answered %s", response.Status)
	}
	var health struct {
		Control   struct{ Owner string }
		Handoff   struct{ Request string }
		Recording struct {
			Active bool
			Render struct{ Status string }
		}
	}
	if err := json.NewDecoder(response.Body).Decode(&health); err != nil {
		return "", err
	}
	switch {
	case health.Control.Owner == "human":
		return "a person has control of it", nil
	case health.Recording.Active:
		return "a recording is running", nil
	case health.Recording.Render.Status == "rendering":
		return "a recording is still being rendered", nil
	case health.Handoff.Request == "pending":
		return "it waits for a person to take over", nil
	}
	return "", nil
}
