package launcher

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"regexp"
	"runtime"
	"time"
)

// screenAddress is the desktop page. A desktop without a password opens for
// anyone at this computer, so the plain page is enough; with one, a ticket
// signs one browser in, once, within a minute. Only the user's browser may get
// it: it is worth the right to take control, which an agent must never have.
func screenAddress(ctx context.Context, desktop Desktop) (string, error) {
	if desktop.human == "" {
		return desktop.Screen + "/", nil
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, desktop.Screen+"/api/v1/embed/tickets", bytes.NewBufferString("{}"))
	if err != nil {
		return "", err
	}
	request.Header.Set("Content-Type", "application/json")
	request.Header.Set("X-Human-Control-Token", desktop.human)
	response, err := http.DefaultClient.Do(request)
	if err != nil {
		return "", err
	}
	defer response.Body.Close()
	var answer struct{ Ticket string }
	if response.StatusCode != http.StatusOK {
		return "", fmt.Errorf("the desktop refused to sign the browser in (%s)", response.Status)
	}
	if err := json.NewDecoder(response.Body).Decode(&answer); err != nil {
		return "", err
	}
	return desktop.Screen + "/#ticket=" + answer.Ticket, nil
}

var errNoBrowser = errors.New("there is no browser to open here")

// openBrowser opens an address in the user's own browser.
func openBrowser(address string) error {
	var command []string
	switch runtime.GOOS {
	case "windows":
		command = []string{"rundll32", "url.dll,FileProtocolHandler", address}
	case "darwin":
		command = []string{"open", address}
	default:
		switch {
		case thisHost().inWSL:
			command = []string{"rundll32.exe", "url.dll,FileProtocolHandler", address}
		case os.Getenv("DISPLAY") != "" || os.Getenv("WAYLAND_DISPLAY") != "":
			command = []string{"xdg-open", address}
		default:
			return errNoBrowser
		}
	}
	process := exec.Command(command[0], command[1:]...)
	if err := process.Start(); err != nil {
		return errNoBrowser
	}
	finished := make(chan error, 1)
	go func() { finished <- process.Wait() }()
	select {
	case err := <-finished:
		if err != nil {
			return errNoBrowser
		}
	case <-time.After(3 * time.Second): // some openers stay until the browser closes
	}
	return nil
}

var downloadPath = regexp.MustCompile(`^/api/v1/(recordings|screenshots)/[A-Za-z0-9._-]+$`)

// download copies a recording or screenshot to this computer. It never replaces
// a file.
func download(ctx context.Context, desktop Desktop, from, to string) (string, error) {
	if !downloadPath.MatchString(from) {
		return "", errors.New("download_path must be a downloadPath that record_screen or a saved screenshot reported")
	}
	if !filepath.IsAbs(to) {
		return "", errors.New("save_to must be an absolute path on the user's computer")
	}
	if info, err := os.Stat(to); err == nil && info.IsDir() {
		to = filepath.Join(to, path.Base(from))
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, desktop.Tools+from, nil)
	if err != nil {
		return "", err
	}
	response, err := (&http.Client{Transport: bearer{desktop.token}}).Do(request)
	if err != nil {
		return "", err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return "", fmt.Errorf("the desktop has no such file (%s)", response.Status)
	}
	file, err := os.OpenFile(to, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o644)
	if err != nil {
		return "", err
	}
	size, err := io.Copy(file, response.Body)
	if err = errors.Join(err, file.Close()); err != nil {
		_ = os.Remove(to)
		return "", err
	}
	return fmt.Sprintf("Saved %s (%d bytes).", to, size), nil
}
