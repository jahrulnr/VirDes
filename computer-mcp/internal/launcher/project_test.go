package launcher

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestProjectFolder(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the cases are Unix paths")
	}
	links := func(folder string) (string, error) {
		switch folder {
		case "/home/me/link-to-home":
			return "/home/me", nil
		case "/home/me/link-to-etc":
			return "/etc", nil
		case "/home/me/gone":
			return "", os.ErrNotExist
		}
		return filepath.Clean(folder), nil
	}
	for folder, allowed := range map[string]bool{
		"/home/me/work/app":       true,
		"/home/me/app":            true,
		"/home/me/Documents/app":  true,
		"/home/mean/app":          true,
		"/media/disk/app":         true,
		"/srv/app":                true,
		"/":                       false,
		"/home":                   false,
		"/home/me":                false,
		"/home/me/":               false,
		"/home/me/Documents":      false,
		"/home/me/.ssh":           false,
		"/home/me/.config/app":    false,
		"/home/me/link-to-home":   false,
		"/home/me/link-to-etc":    false,
		"/home/me/gone":           false,
		"/etc":                    false,
		"/usr/share/app":          false,
		"/var/lib/docker/volumes": false,
	} {
		if _, err := projectFolder(folder, "/home/me", links); (err == nil) != allowed {
			t.Errorf("projectFolder(%s) = %v, allowed %v", folder, err, allowed)
		}
	}
	if _, err := projectFolder("/root/app", "/root", links); err != nil {
		t.Errorf("a project in the home folder of root: %v", err)
	}
}

func TestInWSL(t *testing.T) {
	if got := inWSL(`C:\Users\me\my app`); got != "/mnt/c/Users/me/my app" {
		t.Fatal(got)
	}
}

func TestCreateWithProject(t *testing.T) {
	if runtime.GOOS != "linux" || os.Getuid() == 0 {
		t.Skip("needs an ordinary Linux user")
	}
	project := filepath.Join(t.TempDir(), `a, "b"`)
	if err := os.Mkdir(project, 0o755); err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		access, folder string
		mounted        bool
		remark         string
	}{
		{"", project, false, ""},
		{"read", project, true, "read-only"},
		{"write", project, true, "change on their computer"},
		{"write", "/", false, "not in the desktop"},
	} {
		cluster := newFakeCluster(t)
		config := testConfig()
		config.Project, config.Folder = test.access, test.folder
		docker := &Docker{command: []string{"/usr/bin/docker"}, run: cluster.run}
		_, remark, err := docker.create(context.Background(), config)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(remark, test.remark) || (test.remark == "") != (remark == "") {
			t.Errorf("%s %s: remark %q", test.access, test.folder, remark)
		}
		call := cluster.callsWith("run")[0]
		mount := ""
		for i, argument := range call.command {
			if argument == "--mount" {
				mount = call.command[i+1]
			}
		}
		if (mount != "") != test.mounted {
			t.Fatalf("%s %s: mount %q", test.access, test.folder, mount)
		}
		if !test.mounted {
			if strings.Contains(call.input, "PROJECT_MOUNT") {
				t.Errorf("a desktop without a mount waits for one: %q", call.input)
			}
			continue
		}
		if !strings.Contains(mount, `"source=`+strings.ReplaceAll(project, `"`, `""`)+`"`) {
			t.Errorf("mount = %s", mount)
		}
		if strings.HasSuffix(mount, ",readonly") != (test.access == "read") {
			t.Errorf("%s: mount = %s", test.access, mount)
		}
		if want := fmt.Sprintf("VIRDES_DESKTOP_UID=%d\n", os.Getuid()); !strings.Contains(call.input, want) {
			t.Errorf("%q lacks %q", call.input, want)
		}
	}
}
