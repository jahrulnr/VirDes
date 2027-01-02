package launcher

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Case 30: stop refuses while the desktop is busy or unreadable.
func TestStopRespectsBusyDesktop(t *testing.T) {
	ctx := context.Background()
	for _, test := range []struct {
		name         string
		options      endpointOptions
		wantBlocked  string
		wantStopping bool
	}{
		{"a person has control", endpointOptions{healthBody: `{"control":{"owner":"human"}}`}, "a person has control", false},
		{"a recording runs", endpointOptions{healthBody: `{"recording":{"active":true}}`}, "a recording is running", false},
		{"a recording renders", endpointOptions{healthBody: `{"recording":{"render":{"status":"rendering"}}}`}, "still being rendered", false},
		{"a handoff is pending", endpointOptions{healthBody: `{"handoff":{"request":"pending"}}`}, "take over", false},
		{"health unreadable", endpointOptions{healthStatus: 500, healthBody: `oops`}, "could not be checked", false},
		{"idle desktop", endpointOptions{healthBody: `{}`}, "", true},
	} {
		t.Run(test.name, func(t *testing.T) {
			cluster := newFakeCluster(t)
			cluster.addDesktop(t, "virdes-stop1", "session-a", "/work", true, false, test.options)
			session := newTestSession(cluster, testConfig())
			session.leave("virdes-stop1", false)

			text, err := session.manage(ctx, manageInput{Action: "stop"})
			if test.wantStopping {
				if err != nil {
					t.Fatal(err)
				}
				if !strings.Contains(text, "is stopped") {
					t.Fatalf("text = %q", text)
				}
				if !cluster.hasCallWith("stop", "virdes-stop1") {
					t.Fatal("docker stop was not called")
				}
				return
			}
			if err == nil || !strings.Contains(err.Error(), "was not stopped") ||
				!strings.Contains(err.Error(), test.wantBlocked) {
				t.Fatalf("err = %v, want a stop refusal about %q", err, test.wantBlocked)
			}
			if cluster.hasCallWith("stop", "virdes-stop1") {
				t.Fatal("docker stop ran although the desktop is busy")
			}
		})
	}
}

// Case 31: download validates its paths and never replaces a file.
func TestDownload(t *testing.T) {
	ctx := context.Background()
	endpoint := newDesktopEndpoint(t, endpointOptions{files: map[string]fileResponse{
		"/api/v1/recordings/virdes-1.mp4": {body: []byte("video-bytes")},
	}})
	desktop := Desktop{Tools: endpoint.URL, token: fakeMCPToken}

	for _, from := range []string{
		"/api/v1/control",
		"/api/v1/recordings/../escape",
		"api/v1/recordings/virdes-1.mp4",
		"https://example.com/x.mp4",
	} {
		if _, err := download(ctx, desktop, from, filepath.Join(t.TempDir(), "x.mp4")); err == nil {
			t.Fatalf("download accepted %q", from)
		}
	}
	if _, err := download(ctx, desktop, "/api/v1/recordings/virdes-1.mp4", "relative/file.mp4"); err == nil {
		t.Fatal("a relative save_to was accepted")
	}

	// An existing file is never replaced.
	dir := t.TempDir()
	existing := filepath.Join(dir, "kept.mp4")
	if err := os.WriteFile(existing, []byte("ORIGINAL"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := download(ctx, desktop, "/api/v1/recordings/virdes-1.mp4", existing); err == nil {
		t.Fatal("download replaced an existing file")
	}
	content, err := os.ReadFile(existing)
	if err != nil || string(content) != "ORIGINAL" {
		t.Fatalf("existing file changed: %q %v", content, err)
	}

	// A folder target gets the file name of the download path.
	folder := t.TempDir()
	text, err := download(ctx, desktop, "/api/v1/recordings/virdes-1.mp4", folder)
	if err != nil {
		t.Fatal(err)
	}
	saved := filepath.Join(folder, "virdes-1.mp4")
	content, err = os.ReadFile(saved)
	if err != nil || string(content) != "video-bytes" {
		t.Fatalf("saved file = %q %v; answer %q", content, err, text)
	}

	// A 404 leaves no file behind.
	missing := filepath.Join(t.TempDir(), "gone.mp4")
	if _, err := download(ctx, desktop, "/api/v1/recordings/virdes-404.mp4", missing); err == nil {
		t.Fatal("a missing file downloaded")
	}
	if _, err := os.Stat(missing); !os.IsNotExist(err) {
		t.Fatalf("a file was left behind: %v", err)
	}
}

// Case 32: the screen address carries the ticket; secrets never leak.
func TestShowAndSecrets(t *testing.T) {
	ctx := context.Background()
	t.Setenv("DISPLAY", "")
	t.Setenv("WAYLAND_DISPLAY", "")

	endpoint := newDesktopEndpoint(t, endpointOptions{ticket: "TICKET-9"})
	desktop := Desktop{Name: "virdes-show1", Screen: endpoint.URL, human: fakeHumanSecret, token: fakeMCPToken}

	address, err := screenAddress(ctx, desktop)
	if err != nil {
		t.Fatal(err)
	}
	if address != endpoint.URL+"/#ticket=TICKET-9" {
		t.Fatalf("address = %q", address)
	}

	text, err := show(ctx, desktop)
	if err != nil {
		t.Fatal(err)
	}
	for _, secret := range []string{fakeHumanSecret, fakeMCPToken, "TICKET-9"} {
		if strings.Contains(text, secret) {
			t.Fatalf("show leaked %q: %s", secret, text)
		}
	}
	if !strings.Contains(text, "virdes view virdes-show1") {
		t.Fatalf("show text = %q, want the virdes view hint", text)
	}

	// A refused ticket fails the show, still without secrets.
	refused := newDesktopEndpoint(t, endpointOptions{ticketStatus: 500})
	_, err = show(ctx, Desktop{Name: "virdes-show2", Screen: refused.URL, human: fakeHumanSecret, token: fakeMCPToken})
	if err == nil {
		t.Fatal("show with a refused ticket succeeded")
	}
	for _, secret := range []string{fakeHumanSecret, fakeMCPToken} {
		if strings.Contains(err.Error(), secret) {
			t.Fatalf("error leaked %q: %v", secret, err)
		}
	}

	// status never carries the session's secrets either.
	cluster := newFakeCluster(t)
	cluster.addDesktop(t, "virdes-status1", "session-a", "/work", true, false, endpointOptions{})
	session := newTestSession(cluster, testConfig())
	status, err := session.status(ctx)
	if err != nil {
		t.Fatal(err)
	}
	for _, secret := range []string{fakeHumanSecret, fakeMCPToken, fakeControlToken} {
		if strings.Contains(status, secret) {
			t.Fatalf("status leaked %q", secret)
		}
	}
	if !strings.Contains(status, "virdes-status1") {
		t.Fatalf("status = %q", status)
	}
}

// A desktop without a password opens its plain page and asks for no ticket.
func TestOpenWithoutPassword(t *testing.T) {
	ctx := context.Background()
	t.Setenv("DISPLAY", "")
	t.Setenv("WAYLAND_DISPLAY", "")

	endpoint := newDesktopEndpoint(t, endpointOptions{})
	desktop := Desktop{Name: "virdes-open1", Screen: endpoint.URL, token: fakeMCPToken}

	address, err := screenAddress(ctx, desktop)
	if err != nil {
		t.Fatal(err)
	}
	if address != endpoint.URL+"/" {
		t.Fatalf("address = %q, want the plain page", address)
	}
	if endpoint.ticketHits.Load() != 0 {
		t.Fatal("a ticket was requested for a desktop without a password")
	}

	text, err := show(ctx, desktop)
	if err != nil {
		t.Fatal(err)
	}
	want := "No browser could be opened from here. Give the user this address: " + address
	if text != want {
		t.Fatalf("show text = %q, want %q", text, want)
	}

	// virdes view prints the plain address when no browser opens either.
	cluster := newFakeCluster(t)
	open := cluster.addDesktop(t, "virdes-view1", "", "/work", true, false, endpointOptions{})
	open.env = []string{"CONTROL_TOKEN=" + fakeControlToken, "VIRDES_MCP_TOKEN=" + fakeMCPToken}
	docker := &Docker{command: []string{"/usr/bin/docker"}, run: cluster.run}
	all, err := docker.desktops(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if len(all) != 1 {
		t.Fatalf("desktops = %+v", all)
	}
	var out strings.Builder
	if err := view(ctx, docker, all[0], &out); err != nil {
		t.Fatal(err)
	}
	want = "Open this address: " + all[0].Screen + "/\n"
	if out.String() != want {
		t.Fatalf("view output = %q, want %q", out.String(), want)
	}

	// With a password the ticket flow is unchanged: virdes-view2 has the
	// default environment, which carries a VNC_PASSWORD.
	cluster.addDesktop(t, "virdes-view2", "", "/work", true, false, endpointOptions{})
	out.Reset()
	if err := view(ctx, docker, mustDesktop(t, ctx, docker, "virdes-view2"), &out); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out.String(), "It works once and signs you in") ||
		!strings.Contains(out.String(), "#ticket=") {
		t.Fatalf("view output with a password = %q", out.String())
	}
}

func mustDesktop(t *testing.T, ctx context.Context, docker *Docker, name string) Desktop {
	t.Helper()
	all, err := docker.desktops(ctx)
	if err != nil {
		t.Fatal(err)
	}
	for _, desktop := range all {
		if desktop.Name == name {
			return desktop
		}
	}
	t.Fatalf("no desktop %q", name)
	return Desktop{}
}
