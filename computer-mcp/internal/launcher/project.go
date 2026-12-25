package launcher

import (
	"fmt"
	"os"
	"path"
	"path/filepath"
	"runtime"
	"strings"
)

// projectInDesktop is where a desktop shows the project folder of the user.
const projectInDesktop = "/home/desktop/workspace/host-project"

// personalFolders are not projects, although they lie inside the home folder.
var personalFolders = []string{
	"Desktop", "Documents", "Downloads", "Library", "Movies", "Music", "Pictures",
	"Public", "Templates", "Videos", "AppData", "OneDrive",
}

var systemFolders = []string{
	"/Applications", "/Library", "/System", "/bin", "/boot", "/dev", "/etc", "/lib",
	"/lib32", "/lib64", "/private/etc", "/private/var/db", "/proc", "/root", "/run",
	"/sbin", "/snap", "/sys", "/usr", "/var",
}

// projectFolder resolves folder and refuses one that is certainly not a single
// project, so that an application started from the home folder does not hand
// everything to the desktop. links resolves symbolic links.
func projectFolder(folder, home string, links func(string) (string, error)) (string, error) {
	real, err := links(folder)
	if err != nil {
		return "", fmt.Errorf("%s cannot be read", folder)
	}
	if resolved, err := links(home); err == nil {
		home = resolved
	}
	volume := filepath.VolumeName(real)
	if strings.HasPrefix(volume, `\\`) {
		return "", fmt.Errorf("%s is on a network drive or in WSL, which Docker cannot mount from here", real)
	}
	if real == volume+string(filepath.Separator) || within(home, real) {
		return "", fmt.Errorf("%s holds more than one project", real)
	}
	if inner, err := filepath.Rel(home, real); err == nil && within(real, home) {
		first, _, deeper := strings.Cut(filepath.ToSlash(inner), "/")
		if strings.HasPrefix(first, ".") {
			return "", fmt.Errorf("%s belongs to the settings of the user", real)
		}
		for _, personal := range personalFolders {
			if !deeper && strings.EqualFold(first, personal) {
				return "", fmt.Errorf("%s is a personal folder, not a project", real)
			}
		}
		return real, nil
	}
	system := systemFolders
	if volume != "" {
		system = []string{volume + `\Windows`, volume + `\Program Files`, volume + `\Program Files (x86)`, volume + `\ProgramData`}
	}
	for _, folder := range system {
		if within(real, folder) {
			return "", fmt.Errorf("%s belongs to the system", real)
		}
	}
	return real, nil
}

// within says whether folder is parent or lies in it.
func within(folder, parent string) bool {
	relative, err := filepath.Rel(parent, folder)
	return err == nil && relative != ".." && !strings.HasPrefix(relative, ".."+string(filepath.Separator))
}

// projectArguments gives a new desktop the folder in which the agent works. The
// reason says why it does not, when the user wanted it.
func (d *Docker) projectArguments(config Config) (arguments, settings []string, reason error) {
	if config.Project == "" {
		return nil, nil, nil
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return nil, nil, fmt.Errorf("the home folder of the user is unknown")
	}
	source, err := projectFolder(config.Folder, home, filepath.EvalSymlinks)
	if err != nil {
		return nil, nil, err
	}
	settings = []string{"VIRDES_PROJECT_MOUNT=" + config.Project}
	if runtime.GOOS == "linux" {
		// Files that the desktop writes belong to the user. Docker Desktop does
		// this by itself on the other systems.
		user, group := os.Getuid(), os.Getgid()
		if user == 0 {
			return nil, nil, fmt.Errorf("the launcher runs as root")
		}
		if group < 1000 {
			group = user // a system group, which the desktop has as well
		}
		settings = append(settings, fmt.Sprintf("VIRDES_DESKTOP_UID=%d", user), fmt.Sprintf("VIRDES_DESKTOP_GID=%d", group))
	}
	if len(d.command) > 1 && strings.HasPrefix(strings.ToLower(filepath.Base(d.command[0])), "wsl") {
		source = inWSL(source)
	}
	mount := fmt.Sprintf(`type=bind,"source=%s",target=%s`, strings.ReplaceAll(source, `"`, `""`), projectInDesktop)
	if config.Project == "read" {
		mount += ",readonly"
	}
	return []string{"--mount", mount}, settings, nil
}

// inWSL is where a WSL distribution normally shows a folder of Windows.
func inWSL(folder string) string {
	drive, rest, found := strings.Cut(folder, ":")
	if !found || len(drive) != 1 {
		return folder
	}
	return path.Join("/mnt", strings.ToLower(drive), strings.ReplaceAll(rest, `\`, "/"))
}
