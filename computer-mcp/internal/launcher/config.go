package launcher

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"os"
	"strconv"
	"strings"
	"unicode/utf8"
)

const publishedImage = "ghcr.io/jahrulnr/virdes"

// Config is what the user can set in the environment of the launcher.
type Config struct {
	Image       string
	IdleSeconds int
	MaxRunning  int
	// Session tells the agent sessions of this computer apart, so that a session
	// that was resumed finds its desktop again. Empty when the client gives none.
	Session string
	Folder  string
	// Project is how a new desktop gets Folder: empty for not at all, read, or write.
	Project string
	// Containers gives a new desktop its own Docker, like compose.containers.yaml.
	Containers bool
	// Desktop holds settings that go to a new desktop unchanged.
	Desktop []string
}

// passedOn are the settings of compose.yaml that a user may want for every
// desktop, and their names inside the container.
var passedOn = [][2]string{
	{"VIRDES_WIDTH", "WIDTH"},
	{"VIRDES_HEIGHT", "HEIGHT"},
	{"VIRDES_PROFILE", "VIRDES_PROFILE"},
	{"VIRDES_TAKEOVER", "VIRDES_TAKEOVER"},
	{"VIRDES_CONTROL_IDLE_SECONDS", "VIRDES_CONTROL_IDLE_SECONDS"},
	{"VIRDES_EMBED_ORIGINS", "VIRDES_EMBED_ORIGINS"},
	{"VIRDES_UPLOAD_MAX_MB", "VIRDES_UPLOAD_MAX_MB"},
	{"VIRDES_EVIDENCE_MAX_MB", "VIRDES_EVIDENCE_MAX_MB"},
	{"VIRDES_PASSWORD", "VNC_PASSWORD"},
}

// LoadConfig reads the environment. version is the version of the launcher; a
// released launcher starts the image of the same version.
func LoadConfig(version string, getenv func(string) string) (Config, error) {
	config := Config{Image: getenv("VIRDES_IMAGE")}
	if config.Image == "" {
		config.Image = "virdes:local"
		if version != "dev" {
			config.Image = publishedImage + ":" + version
		}
	}
	var err error
	if config.IdleSeconds, err = number(getenv, "VIRDES_IDLE_STOP_SECONDS", 900, 60, 604800); err != nil {
		return Config{}, err
	}
	if config.MaxRunning, err = number(getenv, "VIRDES_MAX_DESKTOPS", 3, 1, 100); err != nil {
		return Config{}, err
	}
	switch value := getenv("VIRDES_PROJECT"); value {
	case "", "off":
	case "read", "write":
		config.Project = value
	default:
		return Config{}, fmt.Errorf("VIRDES_PROJECT must be off, read, or write")
	}
	switch value := getenv("VIRDES_CONTAINERS"); value {
	case "", "false":
	case "true":
		config.Containers = true
	default:
		return Config{}, fmt.Errorf("VIRDES_CONTAINERS must be true or false")
	}
	// VIRDES_SESSION is for host applications. Claude Code sets the other one.
	for _, name := range []string{"VIRDES_SESSION", "CLAUDE_CODE_SESSION_ID"} {
		if value := getenv(name); value != "" {
			sum := sha256.Sum256([]byte(value))
			config.Session = hex.EncodeToString(sum[:8])
			break
		}
	}
	if password := getenv("VIRDES_PASSWORD"); password != "" && utf8.RuneCountInString(password) < 8 {
		return Config{}, fmt.Errorf("VIRDES_PASSWORD must have at least 8 characters")
	}
	for _, names := range passedOn {
		if value := getenv(names[0]); value != "" {
			if strings.ContainsAny(value, "\r\n") {
				return Config{}, fmt.Errorf("%s must be one line", names[0])
			}
			config.Desktop = append(config.Desktop, names[1]+"="+value)
		}
	}
	config.Folder, _ = os.Getwd()
	return config, nil
}

func number(getenv func(string) string, name string, fallback, low, high int) (int, error) {
	value := getenv(name)
	if value == "" {
		return fallback, nil
	}
	parsed, err := strconv.Atoi(value)
	if err != nil || parsed < low || parsed > high {
		return 0, fmt.Errorf("%s must be a whole number from %d to %d", name, low, high)
	}
	return parsed, nil
}
