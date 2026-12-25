// Package launcher runs on the user's computer, outside Docker. It finds out how
// Docker is used there, gives each agent session its own desktop, and forwards
// the tool calls to it.
package launcher

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

// Docker is the docker program of this computer. Using the program instead of
// the API keeps contexts, Docker Desktop, WSL, and registry logins working the
// way the user set them up.
type Docker struct {
	command []string // the program and its fixed arguments, such as sudo -n docker
	run     runner
	// profile is the AppArmor profile for a desktop, see host.appArmor.
	profile string
}

type runner func(ctx context.Context, command []string, environment []string, input io.Reader) (stdout, stderr []byte, err error)

func execute(ctx context.Context, command, environment []string, input io.Reader) ([]byte, []byte, error) {
	process := exec.CommandContext(ctx, command[0], command[1:]...)
	process.Env = append(os.Environ(), environment...)
	process.Stdin = input
	var stdout, stderr bytes.Buffer
	process.Stdout, process.Stderr = &stdout, &stderr
	err := process.Run()
	return stdout.Bytes(), stderr.Bytes(), err
}

// Output runs one docker command and returns what it printed.
func (d *Docker) Output(ctx context.Context, arguments ...string) ([]byte, error) {
	return d.output(ctx, nil, nil, arguments...)
}

func (d *Docker) output(ctx context.Context, environment []string, input io.Reader, arguments ...string) ([]byte, error) {
	stdout, stderr, err := d.run(ctx, append(append([]string{}, d.command...), arguments...), environment, input)
	if err == nil {
		return stdout, nil
	}
	if ctx.Err() != nil {
		return stdout, fmt.Errorf("docker %s: %w", arguments[0], ctx.Err())
	}
	message := strings.TrimSpace(string(stderr))
	if message == "" {
		message = err.Error()
	}
	return stdout, fmt.Errorf("docker %s: %s", arguments[0], message)
}

// Runtime says which Docker answered.
type Runtime struct {
	Command []string
	Kind    string // Docker Engine, Docker Desktop, or Docker in WSL
	Version string
	System  string // such as linux/amd64
}

func (r Runtime) String() string {
	return fmt.Sprintf("%s %s (%s)", r.Kind, r.Version, r.System)
}

// DockerError is a Docker that cannot be used, with what the user can do.
type DockerError struct{ Problem, Advice string }

func (e *DockerError) Error() string { return e.Problem + " " + e.Advice }

var (
	errNotInstalled = &DockerError{
		"Docker was not found on this computer.",
		"Ask the user to install Docker Desktop (Windows, macOS) or Docker Engine (Linux).",
	}
	errNotRunning = &DockerError{
		"Docker is installed but does not answer.",
		"Ask the user to start Docker, then call again.",
	}
	errPermission = &DockerError{
		"This user is not allowed to use Docker.",
		"Ask the user to run `sudo usermod -aG docker $USER` and to log in again, or to set VIRDES_DOCKER=\"sudo -n docker\" when sudo works without a password. Do not change this yourself.",
	}
	errWindowsContainers = &DockerError{
		"Docker runs Windows containers, but the desktop needs Linux containers.",
		"Ask the user to choose \"Switch to Linux containers\" in the Docker Desktop menu.",
	}
)

// host is what the search for Docker depends on; tests replace it.
type host struct {
	system   string // runtime.GOOS
	override string // VIRDES_DOCKER
	lookPath func(string) (string, error)
	inWSL    bool
	profile  string // VIRDES_APPARMOR
	root     string // of the file system, for appArmor
	run      runner
}

func thisHost() host {
	release, _ := os.ReadFile("/proc/sys/kernel/osrelease")
	return host{
		system:   runtime.GOOS,
		override: os.Getenv("VIRDES_DOCKER"),
		profile:  os.Getenv("VIRDES_APPARMOR"),
		root:     "/",
		lookPath: lookPath,
		inWSL:    strings.Contains(strings.ToLower(string(release)), "microsoft"),
		run:      execute,
	}
}

// lookPath also knows the usual folders: a program started from a menu, such as
// an agent application on macOS, often has a shorter PATH than a terminal.
func lookPath(name string) (string, error) {
	path, err := exec.LookPath(name)
	if err == nil {
		return path, nil
	}
	home, _ := os.UserHomeDir()
	for _, folder := range []string{
		"/usr/local/bin", "/opt/homebrew/bin", "/usr/bin",
		filepath.Join(home, ".docker", "bin"),
		"/Applications/Docker.app/Contents/Resources/bin",
		filepath.Join(os.Getenv("ProgramFiles"), "Docker", "Docker", "resources", "bin"),
	} {
		if path, err := exec.LookPath(filepath.Join(folder, name)); err == nil {
			return path, nil
		}
	}
	return "", err
}

func (h host) candidates() [][]string {
	if fields := strings.Fields(h.override); len(fields) > 0 {
		return [][]string{fields}
	}
	var found [][]string
	if path, err := h.lookPath("docker"); err == nil {
		found = append(found, []string{path})
	}
	if h.system == "windows" {
		if path, err := h.lookPath("wsl.exe"); err == nil {
			found = append(found, []string{path, "docker"})
		}
	}
	return found
}

// findDocker returns the first Docker that can run the desktop. When none can,
// the error is about the first one, which is the one the user knows.
func findDocker(ctx context.Context, h host) (*Docker, Runtime, error) {
	var first error
	for _, command := range h.candidates() {
		docker := &Docker{command: command, run: h.run}
		found, err := h.probe(ctx, docker)
		if err == nil {
			docker.profile = h.appArmor(found.Kind)
			return docker, found, nil
		}
		if first == nil {
			first = err
		}
	}
	if first == nil {
		first = errNotInstalled
	}
	return nil, Runtime{}, first
}

func (h host) probe(ctx context.Context, docker *Docker) (Runtime, error) {
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	raw, err := docker.Output(ctx, "version", "--format", "{{json .Server}}")
	var server *struct {
		Version, Os, Arch string
		Platform          struct{ Name string }
	}
	if err == nil {
		err = json.Unmarshal(raw, &server)
	}
	if err != nil || server == nil {
		return Runtime{}, dockerProblem(err)
	}
	if server.Os == "windows" {
		return Runtime{}, errWindowsContainers
	}
	kind := "Docker Engine"
	switch {
	case strings.Contains(server.Platform.Name, "Docker Desktop"):
		kind = "Docker Desktop"
	case h.inWSL || strings.Contains(strings.ToLower(filepath.Base(docker.command[0])), "wsl"):
		kind = "Docker in WSL"
	}
	return Runtime{docker.command, kind, server.Version, server.Os + "/" + server.Arch}, nil
}

// appArmor chooses the profile in which the browser can build its sandbox. Since
// 23.10, Ubuntu refuses the needed user namespaces to programs without a profile,
// but it has profiles that allow them and restrict nothing. An ordinary user can
// see only their files, not whether they are loaded.
func (h host) appArmor(kind string) string {
	if h.profile != "" {
		return h.profile
	}
	if h.system == "linux" && kind == "Docker Engine" {
		limited, _ := os.ReadFile(filepath.Join(h.root, "/proc/sys/kernel/apparmor_restrict_unprivileged_userns"))
		if strings.TrimSpace(string(limited)) == "1" {
			for _, name := range []string{"runc", "crun", "podman"} {
				if _, err := os.Stat(filepath.Join(h.root, "/etc/apparmor.d", name)); err == nil {
					return name
				}
			}
		}
	}
	return "unconfined"
}

func dockerProblem(err error) error {
	if err == nil {
		return errNotRunning
	}
	message := strings.ToLower(err.Error())
	switch {
	case errors.Is(err, exec.ErrNotFound), errors.Is(err, fs.ErrNotExist),
		strings.Contains(message, "executable file not found"),
		strings.Contains(message, "command not found"),
		strings.Contains(message, "no such file or directory") && !strings.Contains(message, "docker.sock"):
		return errNotInstalled
	case strings.Contains(message, "a password is required"),
		strings.Contains(message, "permission denied"):
		return errPermission
	}
	return &DockerError{errNotRunning.Problem, errNotRunning.Advice + " Docker said: " + lastLine(err.Error())}
}

func lastLine(text string) string {
	lines := strings.Split(strings.TrimSpace(text), "\n")
	return strings.TrimSpace(lines[len(lines)-1])
}
