package launcher

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
)

// Docker inside the desktop changes the isolation, so it must not come by itself.
func TestCreateContainersOnlyWhenAsked(t *testing.T) {
	for _, containers := range []bool{false, true} {
		cluster := newFakeCluster(t)
		config := testConfig()
		config.Containers = containers
		docker := &Docker{command: []string{"/usr/bin/docker"}, run: cluster.run}
		if _, _, err := docker.create(context.Background(), config); err != nil {
			t.Fatal(err)
		}
		call := cluster.callsWith("run")[0]
		all := strings.Join(call.command, " ") + call.input
		for _, part := range []string{"systempaths=unconfined", "/dev/net/tun", "/var/lib/virdes-docker", "VIRDES_CONTAINERS=true"} {
			if strings.Contains(all, part) != containers {
				t.Fatalf("containers %v: %q in %q", containers, part, all)
			}
		}
		if strings.Contains(all, "privileged") || strings.Contains(all, "docker.sock") {
			t.Fatalf("too much access: %q", all)
		}
	}
}

// Case 15: docker run gets no secrets in its arguments; they arrive on stdin.
func TestCreateKeepsSecretsOffArguments(t *testing.T) {
	cluster := newFakeCluster(t)
	config := testConfig()
	config.Desktop = []string{"WIDTH=1280"}
	docker := &Docker{command: []string{"/usr/bin/docker"}, run: cluster.run}

	name, _, err := docker.create(context.Background(), config)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(name, "virdes-") {
		t.Fatalf("name = %q", name)
	}

	runs := cluster.callsWith("run")
	if len(runs) != 1 {
		t.Fatalf("docker run called %d times", len(runs))
	}
	call := runs[0]
	args := dockerArgs(call.command)
	if args[0] != "run" {
		t.Fatalf("args = %v", args)
	}

	settings := map[string]string{}
	for _, line := range strings.Split(call.input, "\n") {
		if key, value, ok := strings.Cut(line, "="); ok {
			settings[key] = value
		}
	}
	// The page needs no password unless the user sets one, so a new desktop
	// gets no VNC_PASSWORD at all.
	if value, ok := settings["VNC_PASSWORD"]; ok {
		t.Fatalf("VNC_PASSWORD = %q, want none by default", value)
	}
	secrets := map[string]string{}
	for _, key := range []string{"CONTROL_TOKEN", "VIRDES_MCP_TOKEN"} {
		value := settings[key]
		if len(value) != 48 || strings.Trim(value, "0123456789abcdef") != "" {
			t.Fatalf("%s = %q, want 48 hex characters", key, value)
		}
		secrets[key] = value
	}
	if secrets["CONTROL_TOKEN"] == secrets["VIRDES_MCP_TOKEN"] {
		t.Fatal("the secrets must be different values")
	}
	if settings["VIRDES_IDLE_STOP_SECONDS"] != "900" {
		t.Fatalf("VIRDES_IDLE_STOP_SECONDS = %q", settings["VIRDES_IDLE_STOP_SECONDS"])
	}
	if settings["WIDTH"] != "1280" {
		t.Fatalf("passed-on setting missing from stdin: %q", call.input)
	}

	joined := strings.Join(call.command, " ")
	for key, value := range secrets {
		if strings.Contains(joined, value) {
			t.Fatalf("%s is in the docker arguments: %s", key, joined)
		}
	}

	for _, pair := range [][2]string{
		{"--pull", "never"},
		{"--env-file", "/dev/stdin"},
	} {
		found := false
		for i := 1; i+1 < len(args); i++ {
			if args[i] == pair[0] && args[i+1] == pair[1] {
				found = true
			}
		}
		if !found {
			t.Fatalf("docker run lacks %s %s: %v", pair[0], pair[1], args)
		}
	}
	for _, flag := range []string{"--detach", "--init"} {
		found := false
		for _, arg := range args {
			if arg == flag {
				found = true
			}
		}
		if !found {
			t.Fatalf("docker run lacks %s: %v", flag, args)
		}
	}
	for _, forbidden := range []string{"--restart", "--volume", "--privileged"} {
		for _, arg := range call.command {
			if arg == forbidden || strings.HasPrefix(arg, forbidden+"=") {
				t.Fatalf("docker run has %s: %v", forbidden, call.command)
			}
		}
	}

	// The name, the three labels, and the loopback-only publishes.
	for i, arg := range args {
		switch arg {
		case "--name":
			if args[i+1] != name {
				t.Fatalf("--name %q, create returned %q", args[i+1], name)
			}
		case "--label":
			// checked below
		case "--publish":
			if !strings.HasPrefix(args[i+1], "127.0.0.1:") {
				t.Fatalf("publish %q is not loopback-only", args[i+1])
			}
		}
	}
	var labels, publishes []string
	for i, arg := range args {
		if i == 0 {
			continue
		}
		switch args[i-1] {
		case "--label":
			labels = append(labels, arg)
		case "--publish":
			publishes = append(publishes, arg)
		}
	}
	for _, want := range []string{
		labelDesktop + "=1",
		labelSession + "=" + config.Session,
		labelFolder + "=" + config.Folder,
	} {
		found := false
		for _, label := range labels {
			if label == want {
				found = true
			}
		}
		if !found {
			t.Fatalf("labels %v lack %q", labels, want)
		}
	}
	wantPublishes := map[string]bool{"127.0.0.1::8080": true, "127.0.0.1::8091": true}
	if len(publishes) != 2 {
		t.Fatalf("publishes = %v", publishes)
	}
	for _, publish := range publishes {
		if !wantPublishes[publish] {
			t.Fatalf("publish %q, want one of %v", publish, wantPublishes)
		}
	}
	if args[len(args)-1] != config.Image {
		t.Fatalf("image = %q, want %q", args[len(args)-1], config.Image)
	}
}

// A password the user set reaches the desktop through the environment file,
// never through the arguments of docker run.
func TestCreatePasswordStaysOffArguments(t *testing.T) {
	cluster := newFakeCluster(t)
	config, err := LoadConfig("dev", envOf(map[string]string{"VIRDES_PASSWORD": "12345678"}))
	if err != nil {
		t.Fatal(err)
	}
	docker := &Docker{command: []string{"/usr/bin/docker"}, run: cluster.run}
	if _, _, err := docker.create(context.Background(), config); err != nil {
		t.Fatal(err)
	}
	runs := cluster.callsWith("run")
	if len(runs) != 1 {
		t.Fatalf("docker run called %d times", len(runs))
	}
	call := runs[0]
	settings := map[string]string{}
	for _, line := range strings.Split(call.input, "\n") {
		if key, value, ok := strings.Cut(line, "="); ok {
			settings[key] = value
		}
	}
	if settings["VNC_PASSWORD"] != "12345678" {
		t.Fatalf("VNC_PASSWORD = %q, want exactly the configured one", settings["VNC_PASSWORD"])
	}
	if strings.Contains(strings.Join(call.command, " "), "12345678") {
		t.Fatalf("the password is in the docker arguments: %s", strings.Join(call.command, " "))
	}
}

// The notices of a desktop without a password name the plain page; a desktop
// with one keeps the ticket wording.
func TestOpenNoticesPassword(t *testing.T) {
	ctx := context.Background()

	// A stopped desktop without a password runs again on a new port, so the
	// notice carries the fresh address.
	cluster := newFakeCluster(t)
	back := cluster.addDesktop(t, "virdes-back1", "session-a", "/work", false, false, endpointOptions{})
	back.env = []string{"CONTROL_TOKEN=" + fakeControlToken, "VIRDES_MCP_TOKEN=" + fakeMCPToken}
	session := newTestSession(cluster, testConfig())
	live, notice, err := session.open(ctx, func(string) {})
	if err != nil {
		t.Fatal(err)
	}
	live.close()
	want := " The user can watch it and take control at " + live.desktop.Screen + ": tell them that address."
	if !strings.HasSuffix(notice, want) {
		t.Fatalf("restart notice = %q, want it to end with %q", notice, want)
	}

	// A new desktop without a password names its page.
	cluster = newFakeCluster(t)
	session = newTestSession(cluster, testConfig())
	live, notice, err = session.open(ctx, func(string) {})
	if err != nil {
		t.Fatal(err)
	}
	live.close()
	if !strings.Contains(notice, "take control at "+live.desktop.Screen+":") ||
		!strings.Contains(notice, "desktop_manage show") {
		t.Fatalf("new-desktop notice = %q, want the page address and desktop_manage show", notice)
	}

	// With a password the notices keep the ticket wording.
	cluster = newFakeCluster(t)
	config := testConfig()
	config.Desktop = []string{"VNC_PASSWORD=12345678"}
	session = newTestSession(cluster, config)
	live, notice, err = session.open(ctx, func(string) {})
	if err != nil {
		t.Fatal(err)
	}
	live.close()
	if !strings.Contains(notice, "virdes view "+live.desktop.Name) ||
		strings.Contains(notice, "take control at") {
		t.Fatalf("password notice = %q, want the virdes view wording", notice)
	}
}

// Case 16: the session key finds its desktop, running or stopped.
func TestChooseSameSession(t *testing.T) {
	ctx := context.Background()

	cluster := newFakeCluster(t)
	cluster.addDesktop(t, "virdes-run1", "session-a", "/work", true, false, endpointOptions{})
	session := newTestSession(cluster, testConfig())
	live, notice, err := session.open(ctx, func(string) {})
	if err != nil {
		t.Fatal(err)
	}
	live.close()
	if live.desktop.Name != "virdes-run1" {
		t.Fatalf("desktop = %q", live.desktop.Name)
	}
	if !strings.Contains(notice, "virdes-run1") {
		t.Fatalf("notice = %q", notice)
	}
	if len(cluster.callsWith("run")) != 0 || len(cluster.callsWith("start")) != 0 {
		t.Fatal("a running desktop of the session must not start or be created again")
	}

	cluster = newFakeCluster(t)
	cluster.addDesktop(t, "virdes-stop1", "session-a", "/work", false, false, endpointOptions{})
	session = newTestSession(cluster, testConfig())
	live, notice, err = session.open(ctx, func(string) {})
	if err != nil {
		t.Fatal(err)
	}
	live.close()
	if !cluster.hasCallWith("start", "virdes-stop1") {
		t.Fatal("the stopped desktop of the session was not started")
	}
	if !strings.Contains(notice, "files are still there") {
		t.Fatalf("notice = %q, want the files-are-kept message", notice)
	}
	if len(cluster.callsWith("run")) != 0 {
		t.Fatal("a stopped desktop of the session must not be replaced by a new one")
	}
}

// Case 17: a session key without a match gets a new desktop.
func TestChooseNewForUnknownSession(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	cluster.addDesktop(t, "virdes-other", "session-b", "/work", true, false, endpointOptions{})
	cluster.addDesktop(t, "virdes-theirs", "session-c", "/work", true, false, endpointOptions{})
	session := newTestSession(cluster, testConfig())

	live, _, err := session.open(ctx, func(string) {})
	if err != nil {
		t.Fatal(err)
	}
	live.close()
	if live.desktop.Name == "virdes-other" || live.desktop.Name == "virdes-theirs" {
		t.Fatalf("session took %q", live.desktop.Name)
	}
	if len(cluster.callsWith("run")) != 1 {
		t.Fatalf("docker run calls = %d, want 1", len(cluster.callsWith("run")))
	}
}

// Case 18: without a session key an unlabelled desktop of the folder is named,
// and new or switch decides what happens next.
func TestChooseWithoutSessionKey(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	cluster.addDesktop(t, "virdes-old1", "", "/work", true, false, endpointOptions{})
	config := testConfig()
	config.Session = ""
	session := newTestSession(cluster, config)

	_, _, err := session.open(ctx, func(string) {})
	if err == nil || !strings.Contains(err.Error(), "virdes-old1") {
		t.Fatalf("err = %v, want it to name virdes-old1", err)
	}
	if len(cluster.callsWith("run")) != 0 {
		t.Fatal("nothing may be created while the choice is open")
	}

	if _, err := session.manage(ctx, manageInput{Action: "new"}); err != nil {
		t.Fatal(err)
	}
	live, _, err := session.open(ctx, func(string) {})
	if err != nil {
		t.Fatal(err)
	}
	live.close()
	if len(cluster.callsWith("run")) != 1 {
		t.Fatalf("after action new, docker run calls = %d, want 1", len(cluster.callsWith("run")))
	}
	if _, err := session.manage(ctx, manageInput{Action: "switch", Name: "virdes-old1"}); err != nil {
		t.Fatal(err)
	}
	live, _, err = session.open(ctx, func(string) {})
	if err != nil {
		t.Fatal(err)
	}
	live.close()
	if live.desktop.Name != "virdes-old1" {
		t.Fatalf("after switch the desktop is %q, want virdes-old1", live.desktop.Name)
	}
	if len(cluster.callsWith("run")) != 1 {
		t.Fatalf("switch created another desktop; run calls = %d", len(cluster.callsWith("run")))
	}
}

// Case 19: with no session key a desktop that has a session label is not offered.
func TestChooseSkipsSessionLabelledDesktop(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	cluster.addDesktop(t, "virdes-theirs", "session-b", "/work", true, false, endpointOptions{})
	config := testConfig()
	config.Session = ""
	session := newTestSession(cluster, config)

	live, _, err := session.open(ctx, func(string) {})
	if err != nil {
		t.Fatal(err)
	}
	live.close()
	if live.desktop.Name == "virdes-theirs" {
		t.Fatal("a desktop of another session was taken silently")
	}
	if len(cluster.callsWith("run")) != 1 {
		t.Fatalf("docker run calls = %d, want 1", len(cluster.callsWith("run")))
	}
}

// Case 20: the running limit stops a new desktop before it is created.
func TestChooseMaxRunning(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	cluster.addDesktop(t, "virdes-busy1", "session-b", "/work", true, false, endpointOptions{})
	config := testConfig()
	config.MaxRunning = 1
	session := newTestSession(cluster, config)

	_, _, err := session.open(ctx, func(string) {})
	if err == nil || !strings.Contains(err.Error(), "virdes-busy1") {
		t.Fatalf("err = %v, want it to name the running desktop", err)
	}
	if len(cluster.callsWith("run")) != 0 {
		t.Fatal("a desktop was created although the limit was reached")
	}
}

// Case 21: a known desktop that is gone is replaced, and the notice says so.
func TestChooseReplacesRemovedDesktop(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	session := newTestSession(cluster, testConfig())
	session.leave("virdes-gone", false)

	live, notice, err := session.open(ctx, func(string) {})
	if err != nil {
		t.Fatal(err)
	}
	live.close()
	if !strings.Contains(notice, "virdes-gone") || !strings.Contains(notice, "files are gone") {
		t.Fatalf("notice = %q, want it to say the old files are gone", notice)
	}
	if len(cluster.callsWith("run")) != 1 {
		t.Fatalf("docker run calls = %d, want 1", len(cluster.callsWith("run")))
	}
}

// Case 22: a container without the launcher label is invisible to it.
func TestForeignContainerInvisible(t *testing.T) {
	ctx := context.Background()
	cluster := newFakeCluster(t)
	cluster.addDesktop(t, "virdes-foreign", "", "/work", true, true, endpointOptions{})
	docker, _, err := findDocker(ctx, launcherHost(cluster))
	if err != nil {
		t.Fatal(err)
	}
	all, err := docker.desktops(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if len(all) != 0 {
		t.Fatalf("desktops = %+v, want none", all)
	}

	session := newTestSession(cluster, testConfig())
	if _, err := session.manage(ctx, manageInput{Action: "switch", Name: "virdes-foreign"}); err == nil {
		t.Fatal("switch to a foreign container succeeded")
	}
	for _, key := range []string{"stop", "start", "rm"} {
		if calls := cluster.callsWith(key); len(calls) != 0 {
			t.Fatalf("docker %s was called for a foreign container: %v", key, calls)
		}
	}
}

// The arguments of a forwarded call arrive as JSON for the checks below.
func rawArguments(t *testing.T, value any) json.RawMessage {
	t.Helper()
	raw, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return raw
}
