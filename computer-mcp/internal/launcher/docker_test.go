package launcher

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func dockerError(t *testing.T, err error) *DockerError {
	t.Helper()
	var problem *DockerError
	if !errors.As(err, &problem) {
		t.Fatalf("error = %v, want a DockerError", err)
	}
	return problem
}

// Case 1: no docker on PATH.
func TestFindDockerNotInstalled(t *testing.T) {
	cluster := newFakeCluster(t)
	_, _, err := findDocker(context.Background(), noDockerHost(cluster))
	if err != errNotInstalled {
		t.Fatalf("err = %v, want errNotInstalled", err)
	}
	if len(cluster.callsWith("version")) != 0 {
		t.Fatal("docker was called although none is installed")
	}
}

// Case 2: the daemon socket refuses this user.
func TestFindDockerPermission(t *testing.T) {
	cluster := newFakeCluster(t)
	cluster.versionFn = func(command, environment []string, input io.Reader) ([]byte, []byte, error) {
		return nil, []byte("permission denied while trying to connect to the Docker daemon socket"), errors.New("exit status 1")
	}
	_, _, err := findDocker(context.Background(), launcherHost(cluster))
	if err != errPermission {
		t.Fatalf("err = %v, want errPermission", err)
	}
}

// Case 3: docker is installed but the daemon is down; Docker's last line shows.
func TestFindDockerNotRunning(t *testing.T) {
	cluster := newFakeCluster(t)
	cluster.versionFn = func(command, environment []string, input io.Reader) ([]byte, []byte, error) {
		return nil, []byte("Cannot connect to the Docker daemon at unix:///var/run/docker.sock.\nIs the docker daemon running?"), errors.New("exit status 1")
	}
	_, _, err := findDocker(context.Background(), launcherHost(cluster))
	problem := dockerError(t, err)
	if problem.Problem != errNotRunning.Problem {
		t.Fatalf("problem = %q, want %q", problem.Problem, errNotRunning.Problem)
	}
	if !strings.Contains(err.Error(), "Is the docker daemon running?") {
		t.Fatalf("error %q does not quote Docker's last line", err)
	}
}

// Case 4: the daemon runs Windows containers.
func TestFindDockerWindowsContainers(t *testing.T) {
	cluster := newFakeCluster(t)
	cluster.probeJSON = `{"Version":"27.0.0","Os":"windows","Arch":"amd64","Platform":{"Name":"Docker Engine"}}`
	_, _, err := findDocker(context.Background(), launcherHost(cluster))
	if err != errWindowsContainers {
		t.Fatalf("err = %v, want errWindowsContainers", err)
	}
}

// Case 5: Docker Desktop is recognised by the platform name.
func TestFindDockerDesktopKind(t *testing.T) {
	cluster := newFakeCluster(t)
	cluster.probeJSON = `{"Version":"4.40.0","Os":"linux","Arch":"amd64","Platform":{"Name":"Docker Desktop 4.40.0 (1234)"}}`
	_, runtime, err := findDocker(context.Background(), launcherHost(cluster))
	if err != nil {
		t.Fatal(err)
	}
	if runtime.Kind != "Docker Desktop" {
		t.Fatalf("kind = %q, want Docker Desktop", runtime.Kind)
	}
}

// Case 6: inside WSL the kind is Docker in WSL.
func TestFindDockerWSLKind(t *testing.T) {
	cluster := newFakeCluster(t)
	h := launcherHost(cluster)
	h.inWSL = true
	_, runtime, err := findDocker(context.Background(), h)
	if err != nil {
		t.Fatal(err)
	}
	if runtime.Kind != "Docker in WSL" {
		t.Fatalf("kind = %q, want Docker in WSL", runtime.Kind)
	}
}

// Case 7: anything else is Docker Engine.
func TestFindDockerEngineKind(t *testing.T) {
	cluster := newFakeCluster(t)
	_, runtime, err := findDocker(context.Background(), launcherHost(cluster))
	if err != nil {
		t.Fatal(err)
	}
	if runtime.Kind != "Docker Engine" {
		t.Fatalf("kind = %q, want Docker Engine", runtime.Kind)
	}
}

// Case 8: on Windows, docker inside WSL is the fallback.
func TestFindDockerWindowsFallsBackToWSL(t *testing.T) {
	cluster := newFakeCluster(t)
	cluster.versionFn = func(command, environment []string, input io.Reader) ([]byte, []byte, error) {
		if strings.Contains(command[0], "wsl") {
			return []byte(cluster.probeJSON), nil, nil
		}
		return nil, []byte("docker: command failed"), errors.New("exit status 1")
	}
	h := host{
		system: "windows",
		lookPath: func(name string) (string, error) {
			switch name {
			case "docker":
				return "/usr/bin/docker", nil
			case "wsl.exe":
				return "/mnt/c/Windows/System32/wsl.exe", nil
			}
			return "", errors.New("not found")
		},
		run: cluster.run,
	}
	_, runtime, err := findDocker(context.Background(), h)
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"/mnt/c/Windows/System32/wsl.exe", "docker"}
	if strings.Join(runtime.Command, " ") != strings.Join(want, " ") {
		t.Fatalf("command = %v, want %v", runtime.Command, want)
	}
	if runtime.Kind != "Docker in WSL" {
		t.Fatalf("kind = %q, want Docker in WSL", runtime.Kind)
	}
}

// Case 9: on Windows, when both fail the first error is the one reported.
func TestFindDockerWindowsReportsFirst(t *testing.T) {
	cluster := newFakeCluster(t)
	cluster.versionFn = func(command, environment []string, input io.Reader) ([]byte, []byte, error) {
		if strings.Contains(command[0], "wsl") {
			return nil, []byte("wsl docker is broken"), errors.New("exit status 1")
		}
		return nil, []byte("the real docker error"), errors.New("exit status 1")
	}
	h := host{
		system: "windows",
		lookPath: func(name string) (string, error) {
			switch name {
			case "docker":
				return "/usr/bin/docker", nil
			case "wsl.exe":
				return "/mnt/c/Windows/System32/wsl.exe", nil
			}
			return "", errors.New("not found")
		},
		run: cluster.run,
	}
	_, _, err := findDocker(context.Background(), h)
	if err == nil || !strings.Contains(err.Error(), "the real docker error") {
		t.Fatalf("err = %v, want the error of the first docker", err)
	}
	if strings.Contains(err.Error(), "wsl docker is broken") {
		t.Fatalf("err = %v mentions the fallback", err)
	}
}

// Case 10: VIRDES_DOCKER replaces the search and its permission error shows.
func TestFindDockerOverride(t *testing.T) {
	cluster := newFakeCluster(t)
	var tried [][]string
	cluster.versionFn = func(command, environment []string, input io.Reader) ([]byte, []byte, error) {
		tried = append(tried, append([]string{}, command...))
		return nil, []byte("sudo: a password is required"), errors.New("exit status 1")
	}
	h := launcherHost(cluster)
	h.override = "sudo -n docker"
	_, _, err := findDocker(context.Background(), h)
	if err != errPermission {
		t.Fatalf("err = %v, want errPermission", err)
	}
	if len(tried) != 1 {
		t.Fatalf("docker was tried %d times, want exactly the override once", len(tried))
	}
	want := []string{"sudo", "-n", "docker", "version", "--format", "{{json .Server}}"}
	if strings.Join(tried[0], " ") != strings.Join(want, " ") {
		t.Fatalf("command = %v, want %v", tried[0], want)
	}
}

func TestAppArmor(t *testing.T) {
	ubuntu := t.TempDir()
	for name, content := range map[string]string{
		"proc/sys/kernel/apparmor_restrict_unprivileged_userns": "1\n",
		"etc/apparmor.d/crun": "profile crun",
	} {
		path := filepath.Join(ubuntu, name)
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	for _, test := range []struct {
		host       host
		kind, want string
	}{
		{host{system: "linux", root: ubuntu}, "Docker Engine", "crun"},
		{host{system: "linux", root: ubuntu}, "Docker Desktop", "unconfined"},
		{host{system: "linux", root: t.TempDir()}, "Docker Engine", "unconfined"},
		{host{system: "windows"}, "Docker in WSL", "unconfined"},
		{host{system: "linux", root: ubuntu, profile: "mine"}, "Docker Engine", "mine"},
	} {
		if got := test.host.appArmor(test.kind); got != test.want {
			t.Errorf("%+v %s: %q, want %q", test.host, test.kind, got, test.want)
		}
	}
}
