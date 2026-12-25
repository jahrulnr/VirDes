package launcher

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"runtime"
	"slices"
	"strings"
	"time"
)

// Labels mark the desktops of the launcher. Nothing without labelDesktop is ever
// listed, started, stopped, or removed.
const (
	labelDesktop = "virdes.desktop"
	labelSession = "virdes.session"
	labelFolder  = "virdes.folder"
	labelProject = "virdes.project"
)

// Desktop is one container of the launcher.
type Desktop struct {
	Name, Image     string
	Session, Folder string
	Project         string // read or write when Folder is mounted
	Running         bool
	Health          string
	Created         time.Time
	Started         time.Time
	Finished        time.Time
	Screen, Tools   string // addresses, empty while it does not run
	exitCode        int
	human, token    string
}

// desktops returns the launcher's desktops, the newest first.
func (d *Docker) desktops(ctx context.Context) ([]Desktop, error) {
	raw, err := d.Output(ctx, "ps", "--all", "--quiet", "--no-trunc", "--filter", "label="+labelDesktop)
	if err != nil {
		return nil, err
	}
	ids := strings.Fields(string(raw))
	if len(ids) == 0 {
		return nil, nil
	}
	return d.inspect(ctx, ids...)
}

func (d *Docker) desktop(ctx context.Context, name string) (Desktop, bool, error) {
	all, err := d.desktops(ctx)
	if err != nil {
		return Desktop{}, false, err
	}
	for _, desktop := range all {
		if desktop.Name == name {
			return desktop, true, nil
		}
	}
	return Desktop{}, false, nil
}

func (d *Docker) inspect(ctx context.Context, ids ...string) ([]Desktop, error) {
	raw, err := d.Output(ctx, append([]string{"container", "inspect"}, ids...)...)
	var containers []struct {
		Name    string
		Created time.Time
		State   struct {
			Running    bool
			ExitCode   int
			StartedAt  time.Time
			FinishedAt time.Time
			Health     *struct{ Status string }
		}
		Config struct {
			Image  string
			Env    []string
			Labels map[string]string
		}
		NetworkSettings struct {
			Ports map[string][]struct{ HostPort string }
		}
	}
	// A container that disappeared since the listing is an error of docker, but
	// the others are still in the answer.
	if parse := json.Unmarshal(raw, &containers); parse != nil {
		return nil, errors.Join(err, parse)
	}
	found := make([]Desktop, 0, len(containers))
	for _, container := range containers {
		if _, ours := container.Config.Labels[labelDesktop]; !ours {
			continue
		}
		desktop := Desktop{
			Name: strings.TrimPrefix(container.Name, "/"), Image: container.Config.Image,
			Session: container.Config.Labels[labelSession], Folder: container.Config.Labels[labelFolder],
			Project: container.Config.Labels[labelProject],
			Running: container.State.Running, Created: container.Created,
			Started: container.State.StartedAt, Finished: container.State.FinishedAt,
			exitCode: container.State.ExitCode,
		}
		if container.State.Health != nil {
			desktop.Health = container.State.Health.Status
		}
		for _, entry := range container.Config.Env {
			switch name, value, _ := strings.Cut(entry, "="); name {
			case "VNC_PASSWORD":
				desktop.human = value
			case "VIRDES_MCP_TOKEN":
				desktop.token = value
			}
		}
		address := func(port string) string {
			if published := container.NetworkSettings.Ports[port]; desktop.Running && len(published) > 0 {
				return "http://127.0.0.1:" + published[0].HostPort
			}
			return ""
		}
		desktop.Screen, desktop.Tools = address("8080/tcp"), address("8091/tcp")
		found = append(found, desktop)
	}
	slices.SortFunc(found, func(a, b Desktop) int { return b.Created.Compare(a.Created) })
	return found, nil
}

// create starts a new desktop and returns its name. The remark is for the agent.
func (d *Docker) create(ctx context.Context, config Config) (name, remark string, err error) {
	name = "virdes-" + secret(3)
	settings := append([]string{
		"VNC_PASSWORD=" + secret(24),
		"CONTROL_TOKEN=" + secret(24),
		"VIRDES_MCP_TOKEN=" + secret(24),
		fmt.Sprintf("VIRDES_IDLE_STOP_SECONDS=%d", config.IdleSeconds),
	}, config.Desktop...)
	arguments := []string{
		"run", "--detach", "--name", name, "--init", "--pull", "never",
		"--label", labelDesktop + "=1",
		"--label", labelSession + "=" + config.Session,
		"--label", labelFolder + "=" + config.Folder,
		"--publish", "127.0.0.1::8080", "--publish", "127.0.0.1::8091",
		"--shm-size", "1g",
		"--security-opt", "seccomp=unconfined", "--security-opt", "apparmor=" + d.profile,
		"--cap-drop", "AUDIT_WRITE", "--cap-drop", "MKNOD", "--cap-drop", "NET_RAW",
	}
	mount, identity, reason := d.projectArguments(config)
	switch {
	case reason != nil:
		remark = fmt.Sprintf(" The project folder is not in the desktop: %v.", reason)
	case mount != nil:
		arguments = append(append(arguments, mount...), "--label", labelProject+"="+config.Project)
		settings = append(settings, identity...)
		remark = " " + projectRemark(config.Project, config.Folder)
	}
	if config.Containers {
		settings = append(settings, "VIRDES_CONTAINERS=true")
		arguments = append(arguments, "--security-opt", "systempaths=unconfined",
			"--device", "/dev/net/tun", "--volume", "/var/lib/virdes-docker")
	}
	// The secrets must not be in the arguments, which every user of the computer
	// can list. sudo and WSL do not pass the environment on, Windows has no
	// /dev/stdin.
	if runtime.GOOS == "windows" && len(d.command) == 1 {
		for _, setting := range settings {
			key, _, _ := strings.Cut(setting, "=")
			arguments = append(arguments, "--env", key)
		}
		_, err = d.output(ctx, settings, nil, append(arguments, config.Image)...)
		return name, remark, err
	}
	input := bytes.NewBufferString(strings.Join(settings, "\n") + "\n")
	_, err = d.output(ctx, nil, input, append(arguments, "--env-file", "/dev/stdin", config.Image)...)
	return name, remark, err
}

func projectRemark(access, folder string) string {
	if access == "write" {
		return fmt.Sprintf("Its ~/workspace/host-project is the user's folder %s itself: every change there is a change on their computer.", folder)
	}
	return fmt.Sprintf("Its ~/workspace/host-project shows the user's folder %s, read-only. Copy it to another folder in ~/workspace when a build has to write.", folder)
}

func secret(bytes int) string {
	raw := make([]byte, bytes)
	_, _ = rand.Read(raw) // never fails; see crypto/rand
	return hex.EncodeToString(raw)
}

// waitHealthy returns the desktop as soon as its screen and tools answer.
func (d *Docker) waitHealthy(ctx context.Context, name string) (Desktop, error) {
	for {
		desktop, found, err := d.desktop(ctx, name)
		switch {
		case err != nil:
			return Desktop{}, err
		case !found:
			return Desktop{}, fmt.Errorf("desktop %s was removed while it started", name)
		case !desktop.Running:
			return Desktop{}, fmt.Errorf("desktop %s stopped while it started (exit code %d): %s", name, desktop.exitCode, d.lastLog(ctx, name))
		case desktop.ready(ctx):
			return desktop, nil
		case desktop.Health == "healthy":
			return Desktop{}, fmt.Errorf("desktop %s runs, but %s does not answer from this computer. This happens when Docker runs on another computer, or in WSL with mirrored networking", name, desktop.Tools)
		}
		select {
		case <-ctx.Done():
			return Desktop{}, fmt.Errorf("desktop %s did not become ready: %s", name, d.lastLog(context.WithoutCancel(ctx), name))
		case <-time.After(500 * time.Millisecond):
		}
	}
}

// ready asks the same questions as the health check of the image, which Docker
// repeats only every five seconds.
func (desktop Desktop) ready(ctx context.Context) bool {
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	client := &http.Client{Transport: bearer{desktop.token}}
	for _, address := range []string{desktop.Screen + "/api/v1/health", desktop.Tools + "/healthz"} {
		request, err := http.NewRequestWithContext(ctx, http.MethodGet, address, nil)
		if err != nil {
			return false
		}
		response, err := client.Do(request)
		if err != nil {
			return false
		}
		var health struct {
			Display struct{ Ready *bool }
		}
		err = json.NewDecoder(response.Body).Decode(&health)
		_ = response.Body.Close()
		if response.StatusCode != http.StatusOK || err != nil {
			return false
		}
		if drawn := health.Display.Ready; drawn != nil && !*drawn {
			return false
		}
	}
	return true
}

func (d *Docker) lastLog(ctx context.Context, name string) string {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	stdout, stderr, _ := d.run(ctx, append(append([]string{}, d.command...), "logs", "--tail", "5", name), nil, nil)
	return strings.TrimSpace(string(stdout) + string(stderr))
}
