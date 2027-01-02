package launcher

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

const (
	// answerWithin is how long a tool call waits for a desktop that starts. MCP
	// clients give up on a call after a minute or more; the start goes on.
	answerWithin = 45 * time.Second
	startWithin  = 3 * time.Minute
)

// Session is one agent session and its desktop.
type Session struct {
	config Config
	host   host

	mu       sync.Mutex
	name     string // the desktop of this session, once it is known
	fresh    bool   // the agent asked for a new desktop
	live     *connection
	starting *start
}

func NewSession(config Config) *Session {
	return &Session{config: config, host: thisHost()}
}

// connection is a running desktop with its tools.
type connection struct {
	desktop Desktop
	tools   *mcp.ClientSession

	mu      sync.Mutex
	browser *mcp.ClientSession
}

func (c *connection) close() {
	c.mu.Lock()
	defer c.mu.Unlock()
	_ = c.tools.Close()
	if c.browser != nil {
		_ = c.browser.Close()
		c.browser = nil
	}
}

// answers says whether the desktop still runs. Docker closes the port of a
// stopped container, so this costs nothing on the way to a tool call.
func (c *connection) answers() bool {
	address, err := url.Parse(c.desktop.Tools)
	if err != nil {
		return false
	}
	probe, err := net.DialTimeout("tcp", address.Host, 2*time.Second)
	if err != nil {
		return false
	}
	_ = probe.Close()
	return true
}

// start is one attempt to get the desktop ready. It continues when the call
// that began it gives up.
type start struct {
	done   chan struct{}
	live   *connection
	notice string
	err    error

	mu       sync.Mutex
	progress string
}

func (s *start) report(line string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.progress = line
}

func (s *start) status() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.progress
}

// stillStarting answers a call that would have to wait too long.
type stillStarting struct{ progress string }

func (e stillStarting) Error() string {
	return e.progress + " Nothing went wrong: wait half a minute, then make the same call again."
}

// connect returns the desktop of this session and starts it when necessary. The
// notice tells the agent about a start, once.
func (s *Session) connect(ctx context.Context) (*connection, string, error) {
	s.mu.Lock()
	if s.live != nil {
		if s.live.answers() {
			defer s.mu.Unlock()
			return s.live, "", nil
		}
		s.live.close()
		s.live = nil
	}
	attempt := s.starting
	if attempt == nil {
		attempt = &start{done: make(chan struct{}), progress: "The desktop is starting."}
		s.starting = attempt
		go s.run(attempt)
	}
	s.mu.Unlock()

	timer := time.NewTimer(answerWithin)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return nil, "", ctx.Err()
	case <-timer.C:
		return nil, "", stillStarting{attempt.status()}
	case <-attempt.done:
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.starting == attempt {
		s.starting = nil // the first call to see the end takes the notice
		return attempt.live, attempt.notice, attempt.err
	}
	return attempt.live, "", attempt.err
}

func (s *Session) run(attempt *start) {
	defer close(attempt.done)
	live, notice, err := s.open(context.Background(), attempt.report)
	attempt.live, attempt.notice, attempt.err = live, notice, err
	if err == nil {
		s.mu.Lock()
		s.live, s.fresh = live, false
		s.mu.Unlock()
	}
}

func (s *Session) open(ctx context.Context, report func(string)) (*connection, string, error) {
	docker, _, err := findDocker(ctx, s.host)
	if err != nil {
		return nil, "", err
	}
	all, err := docker.desktops(ctx)
	if err != nil {
		return nil, "", err
	}
	s.mu.Lock()
	name, fresh := s.name, s.fresh
	s.mu.Unlock()

	desktop, found, err := s.choose(all, name, fresh)
	if err != nil {
		return nil, "", err
	}
	var notice, remark string
	created, restarted := false, false
	switch {
	case found && desktop.Running:
		if name == "" {
			notice = fmt.Sprintf("Continuing in desktop %s, which this session used before.", desktop.Name)
		}
	case found:
		if err := s.room(all); err != nil {
			return nil, "", err
		}
		if _, err := docker.Output(ctx, "start", desktop.Name); err != nil {
			return nil, "", err
		}
		notice = fmt.Sprintf("Desktop %s had stopped and runs again. Its files are still there. Windows, terminals, and programs that were open are gone.", desktop.Name)
		restarted = true
	default:
		if err := s.room(all); err != nil {
			return nil, "", err
		}
		if err := docker.prepareImage(ctx, s.config.Image, report); err != nil {
			return nil, "", err
		}
		report("The desktop is starting.")
		if desktop.Name, remark, err = docker.create(ctx, s.config); err != nil {
			return nil, "", err
		}
		created = true
	}
	s.mu.Lock()
	s.name = desktop.Name // also when the rest fails, so that no second one is created
	s.mu.Unlock()

	ready, cancel := context.WithTimeout(ctx, startWithin)
	defer cancel()
	if desktop, err = docker.waitHealthy(ready, desktop.Name); err != nil {
		return nil, "", err
	}
	// The page address and the password state are known only once the desktop
	// is healthy, so the notices that name them are made here.
	switch {
	case created:
		if desktop.human == "" {
			notice = fmt.Sprintf("Started desktop %s for this session. It is new and empty. The user can watch it and take control at %s: tell them that address, or open it for them with desktop_manage show.", desktop.Name, desktop.Screen)
		} else {
			notice = fmt.Sprintf("Started desktop %s for this session. It is new and empty. The user can watch it: offer to open it with desktop_manage show, or tell them the command `virdes view %s`.", desktop.Name, desktop.Name)
		}
		notice += remark
		if name != "" {
			notice = fmt.Sprintf("Desktop %s does not exist any more, and its files are gone. ", name) + notice
		}
	case restarted && desktop.human == "":
		notice += fmt.Sprintf(" The user can watch it and take control at %s: tell them that address.", desktop.Screen)
	}
	live := &connection{desktop: desktop}
	if live.tools, err = dial(ready, desktop, "/mcp"); err != nil {
		return nil, "", fmt.Errorf("desktop %s refused the connection: %w", desktop.Name, err)
	}
	return live, notice, nil
}

// choose finds the desktop that this session should continue in. A desktop that
// belongs to another session is never taken silently: two rooms can work in the
// same folder.
func (s *Session) choose(all []Desktop, name string, fresh bool) (Desktop, bool, error) {
	if name != "" {
		for _, desktop := range all {
			if desktop.Name == name {
				return desktop, true, nil
			}
		}
		return Desktop{}, false, nil
	}
	if fresh {
		return Desktop{}, false, nil
	}
	var here []string
	for _, desktop := range all {
		if s.config.Session != "" && desktop.Session == s.config.Session {
			return desktop, true, nil
		}
		if s.config.Session == "" && desktop.Session == "" && desktop.Folder == s.config.Folder {
			here = append(here, describe(desktop))
		}
	}
	if len(here) > 0 {
		return Desktop{}, false, fmt.Errorf("there are already desktops from this folder:\n%s\nIf one of them is yours from earlier in this conversation, call desktop_manage with action switch and its name. Otherwise call desktop_manage with action new. A running one may belong to another agent", strings.Join(here, "\n"))
	}
	return Desktop{}, false, nil
}

func (s *Session) room(all []Desktop) error {
	var running []string
	for _, desktop := range all {
		if desktop.Running {
			running = append(running, describe(desktop))
		}
	}
	if len(running) < s.config.MaxRunning {
		return nil
	}
	return fmt.Errorf("%d desktops run already, which is the limit on this computer:\n%s\nAn unused one stops by itself. Wait, or ask the user which one to stop with `virdes stop NAME`, or to raise VIRDES_MAX_DESKTOPS. Do not stop one that is not yours", len(running), strings.Join(running, "\n"))
}

func describe(desktop Desktop) string {
	state := "stopped " + ago(desktop.Finished)
	if desktop.Running {
		state = "running, started " + ago(desktop.Started)
	}
	return fmt.Sprintf("- %s: %s, from %s", desktop.Name, state, desktop.Folder)
}

type bearer struct{ token string }

func (b bearer) RoundTrip(request *http.Request) (*http.Response, error) {
	request = request.Clone(request.Context())
	request.Header.Set("Authorization", "Bearer "+b.token)
	return http.DefaultTransport.RoundTrip(request)
}

func dial(ctx context.Context, desktop Desktop, path string) (*mcp.ClientSession, error) {
	// No capabilities: Playwright asks a client with roots for its folders and
	// waits a minute for the answer, which could only arrive on another stream.
	client := mcp.NewClient(&mcp.Implementation{Name: "virdes", Version: "1"},
		&mcp.ClientOptions{Capabilities: &mcp.ClientCapabilities{}})
	return client.Connect(ctx, &mcp.StreamableClientTransport{
		Endpoint:             desktop.Tools + path,
		HTTPClient:           &http.Client{Transport: bearer{desktop.token}},
		DisableStandaloneSSE: true,
		MaxRetries:           -1,
	}, nil)
}

// browserSession opens the Playwright session on first use: it starts Chromium.
func (c *connection) browserSession(ctx context.Context) (*mcp.ClientSession, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	// The browser tools come up some seconds after the desktop.
	for attempt := 0; c.browser == nil; attempt++ {
		browser, err := dial(ctx, c.desktop, "/playwright/mcp")
		if err == nil {
			c.browser = browser
			break
		}
		if attempt == 20 {
			return nil, err
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(time.Second):
		}
	}
	return c.browser, nil
}

func (c *connection) forgetBrowser(old *mcp.ClientSession) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.browser == old {
		_ = old.Close()
		c.browser = nil
	}
}

// Call forwards one tool call to the desktop.
func (s *Session) Call(ctx context.Context, tool string, arguments json.RawMessage, browser bool) (*mcp.CallToolResult, error) {
	live, notice, err := s.connect(ctx)
	if err != nil {
		return nil, err
	}
	target := live.tools
	if browser {
		if target, err = live.browserSession(ctx); err != nil {
			return nil, withNotice(notice, fmt.Errorf("the browser tools do not answer: %w", err))
		}
	}
	if len(arguments) == 0 {
		arguments = json.RawMessage("{}")
	}
	result, err := target.CallTool(ctx, &mcp.CallToolParams{Name: tool, Arguments: arguments})
	if err != nil {
		if browser {
			live.forgetBrowser(target)
		}
		if ctx.Err() == nil && !live.answers() {
			err = errors.New("the desktop stopped during this call. The next call starts it again; look at the screen first, because the step may or may not have happened")
		}
		return nil, withNotice(notice, err)
	}
	if notice != "" {
		result.Content = append([]mcp.Content{&mcp.TextContent{Text: notice}}, result.Content...)
	}
	return result, nil
}

func withNotice(notice string, err error) error {
	if notice == "" {
		return err
	}
	return fmt.Errorf("%s\n%w", notice, err)
}
