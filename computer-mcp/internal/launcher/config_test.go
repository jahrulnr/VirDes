package launcher

import (
	"crypto/sha256"
	"encoding/hex"
	"strings"
	"testing"
)

func envOf(values map[string]string) func(string) string {
	return func(name string) string { return values[name] }
}

// Case 11: image defaults and overrides.
func TestLoadConfigImage(t *testing.T) {
	dev, err := LoadConfig("dev", envOf(nil))
	if err != nil {
		t.Fatal(err)
	}
	if dev.Image != "virdes:local" || dev.IdleSeconds != 900 || dev.MaxRunning != 3 {
		t.Fatalf("dev config = %+v", dev)
	}
	released, err := LoadConfig("0.2.0", envOf(nil))
	if err != nil {
		t.Fatal(err)
	}
	if released.Image != "ghcr.io/jahrulnr/virdes:0.2.0" {
		t.Fatalf("released image = %q", released.Image)
	}
	custom, err := LoadConfig("0.2.0", envOf(map[string]string{"VIRDES_IMAGE": "example.com/virdes:9"}))
	if err != nil {
		t.Fatal(err)
	}
	if custom.Image != "example.com/virdes:9" {
		t.Fatalf("VIRDES_IMAGE lost to %q", custom.Image)
	}
}

// Case 12: out-of-range settings are configuration errors.
func TestLoadConfigRanges(t *testing.T) {
	for _, env := range []map[string]string{
		{"VIRDES_IDLE_STOP_SECONDS": "59"},
		{"VIRDES_IDLE_STOP_SECONDS": "abc"},
		{"VIRDES_IDLE_STOP_SECONDS": "604801"},
		{"VIRDES_MAX_DESKTOPS": "0"},
		{"VIRDES_CONTAINERS": "yes"},
		{"VIRDES_PROJECT": "true"},
	} {
		if _, err := LoadConfig("dev", envOf(env)); err == nil {
			t.Fatalf("%v: want an error", env)
		}
	}
	ok, err := LoadConfig("dev", envOf(map[string]string{
		"VIRDES_IDLE_STOP_SECONDS": "60",
		"VIRDES_MAX_DESKTOPS":      "100",
	}))
	if err != nil {
		t.Fatal(err)
	}
	if ok.IdleSeconds != 60 || ok.MaxRunning != 100 {
		t.Fatalf("boundary config = %+v", ok)
	}
}

// Case 13: VIRDES_SESSION wins and only its hash is kept.
func TestLoadConfigSession(t *testing.T) {
	config, err := LoadConfig("dev", envOf(map[string]string{
		"VIRDES_SESSION":         "raw-session-value-123",
		"CLAUDE_CODE_SESSION_ID": "claude-session-456",
	}))
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256([]byte("raw-session-value-123"))
	want := hex.EncodeToString(sum[:8])
	if config.Session != want {
		t.Fatalf("session = %q, want the hash of VIRDES_SESSION %q", config.Session, want)
	}
	if strings.Contains(config.Session, "raw-session") || strings.Contains(config.Session, "claude") {
		t.Fatalf("the raw session value leaks into Config.Session: %q", config.Session)
	}

	fallback, err := LoadConfig("dev", envOf(map[string]string{"CLAUDE_CODE_SESSION_ID": "claude-session-456"}))
	if err != nil {
		t.Fatal(err)
	}
	sum = sha256.Sum256([]byte("claude-session-456"))
	if fallback.Session != hex.EncodeToString(sum[:8]) {
		t.Fatalf("fallback session = %q", fallback.Session)
	}
}

// Case 14: settings pass through to the desktop; a newline is refused.
func TestLoadConfigDesktop(t *testing.T) {
	config, err := LoadConfig("dev", envOf(map[string]string{
		"VIRDES_PROFILE": "demo",
		"VIRDES_WIDTH":   "1280",
	}))
	if err != nil {
		t.Fatal(err)
	}
	joined := strings.Join(config.Desktop, "\n")
	for _, want := range []string{"VIRDES_PROFILE=demo", "WIDTH=1280"} {
		if !strings.Contains(joined, want) {
			t.Fatalf("desktop settings %q lack %q", joined, want)
		}
	}
	for _, env := range []map[string]string{
		{"VIRDES_PROFILE": "demo\nVIRDES_MCP_TOKEN=stolen"},
		{"VIRDES_WIDTH": "1280\r\n"},
	} {
		if _, err := LoadConfig("dev", envOf(env)); err == nil {
			t.Fatalf("%v: want an error for a multi-line value", env)
		}
	}
}

// VIRDES_PASSWORD becomes the desktop's VNC_PASSWORD; a short one is refused.
func TestLoadConfigPassword(t *testing.T) {
	config, err := LoadConfig("dev", envOf(map[string]string{"VIRDES_PASSWORD": "12345678"}))
	if err != nil {
		t.Fatal(err)
	}
	joined := strings.Join(config.Desktop, "\n")
	if !strings.Contains(joined, "VNC_PASSWORD=12345678") {
		t.Fatalf("desktop settings %q lack VNC_PASSWORD=12345678", joined)
	}
	for _, env := range []map[string]string{
		{"VIRDES_PASSWORD": "short"},
		{"VIRDES_PASSWORD": "1234567"},
	} {
		if _, err := LoadConfig("dev", envOf(env)); err == nil ||
			!strings.Contains(err.Error(), "VIRDES_PASSWORD must have at least 8 characters") {
			t.Fatalf("%v: err = %v, want the 8-character refusal", env, err)
		}
	}
}
