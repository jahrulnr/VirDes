package launcher

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// The tests of the launcher run without Docker, a network beyond loopback, or
// a browser. fakeCluster plays docker: it records every call and answers from
// an in-memory set of desktops. Each desktop's HTTP side is a desktopEndpoint,
// a real server on 127.0.0.1 that serves the routes the launcher uses.

const (
	fakeMCPToken     = "test-mcp-token-0123456789abcdef"
	fakeHumanSecret  = "test-human-secret-0123456789"
	fakeControlToken = "test-control-token-0123456789"
)

// fakeCall is one docker invocation as the launcher made it.
type fakeCall struct {
	command []string
	env     []string
	input   string
}

// fakeFailure is a canned docker failure for one subcommand.
type fakeFailure struct {
	stderr string
	err    error
}

// fakeCluster is the docker of a test.
type fakeCluster struct {
	mu           sync.Mutex
	t            *testing.T
	desktops     []*fakeDesktop
	calls        []fakeCall
	newEndpoint  func(endpointOptions) *desktopEndpoint
	probeJSON    string
	versionFn    func(command, environment []string, input io.Reader) ([]byte, []byte, error)
	fail         map[string]fakeFailure
	imageMissing bool
	runDelay     time.Duration
}

func newFakeCluster(t *testing.T) *fakeCluster {
	t.Helper()
	cluster := &fakeCluster{
		t:         t,
		probeJSON: `{"Version":"27.0.0","Os":"linux","Arch":"amd64","Platform":{"Name":"Docker Engine 27.0.0"}}`,
		fail:      map[string]fakeFailure{},
	}
	cluster.newEndpoint = func(options endpointOptions) *desktopEndpoint {
		return newDesktopEndpoint(t, options)
	}
	return cluster
}

// run is the runner of the fake docker.
func (c *fakeCluster) run(ctx context.Context, command, environment []string, input io.Reader) ([]byte, []byte, error) {
	var data []byte
	if input != nil {
		data, _ = io.ReadAll(input)
	}
	args := dockerArgs(command)
	key := callKey(args)

	c.mu.Lock()
	c.calls = append(c.calls, fakeCall{
		command: append([]string{}, command...),
		env:     append([]string{}, environment...),
		input:   string(data),
	})
	c.mu.Unlock()

	if key == "version" && c.versionFn != nil {
		return c.versionFn(command, environment, bytes.NewReader(data))
	}
	c.mu.Lock()
	failure, failed := c.fail[key]
	c.mu.Unlock()
	if failed {
		return nil, []byte(failure.stderr), failure.err
	}

	switch key {
	case "version":
		return []byte(c.probeJSON), nil, nil
	case "ps":
		var ids strings.Builder
		c.mu.Lock()
		for _, desktop := range c.desktops {
			ids.WriteString(desktop.id + "\n")
		}
		c.mu.Unlock()
		return []byte(ids.String()), nil, nil
	case "container inspect":
		raw, err := c.inspect(args[2:])
		return raw, nil, err
	case "image inspect":
		if c.imageMissing {
			return nil, []byte("Error response from daemon: No such image"), errors.New("exit status 1")
		}
		return []byte("sha256:fakeimage\n"), nil, nil
	case "run":
		if c.runDelay > 0 {
			time.Sleep(c.runDelay)
		}
		return c.startContainer(string(data), args[1:])
	case "start", "stop", "rm":
		return c.changeState(key, args[len(args)-1])
	case "logs":
		return []byte("fake desktop log\n"), nil, nil
	}
	return nil, nil, fmt.Errorf("fake docker: unexpected command %v", command)
}

// dockerArgs finds where the docker arguments start: after the program and its
// fixed arguments (sudo -n docker, wsl.exe docker, or the plain path).
func dockerArgs(command []string) []string {
	for i, arg := range command {
		switch arg {
		case "version", "ps", "container", "image", "run", "start", "stop", "rm", "logs":
			return command[i:]
		}
	}
	return nil
}

// callKey names a docker call the way the fake records failures.
func callKey(args []string) string {
	if len(args) == 0 {
		return ""
	}
	if (args[0] == "container" || args[0] == "image") && len(args) > 1 {
		return args[0] + " " + args[1]
	}
	return args[0]
}

func (c *fakeCluster) inspect(ids []string) ([]byte, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	wanted := map[string]bool{}
	for _, id := range ids {
		wanted[id] = true
	}
	documents := []map[string]any{}
	for _, desktop := range c.desktops {
		if wanted[desktop.id] {
			documents = append(documents, desktop.document())
		}
	}
	return json.Marshal(documents)
}

// update changes a desktop the way docker would between calls.
func (c *fakeCluster) update(name string, change func(*fakeDesktop)) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, desktop := range c.desktops {
		if desktop.name == name {
			change(desktop)
		}
	}
}

func (c *fakeCluster) startContainer(input string, args []string) ([]byte, []byte, error) {
	env := envLines(input)
	settings := map[string]string{}
	for _, line := range env {
		if key, value, ok := strings.Cut(line, "="); ok {
			settings[key] = value
		}
	}
	desktop := &fakeDesktop{
		id:      "id-" + fakeName(args),
		name:    fakeName(args),
		image:   args[len(args)-1],
		session: labelValue(args, labelSession),
		folder:  labelValue(args, labelFolder),
		running: true,
		created: time.Now(),
		started: time.Now(),
		health:  "healthy",
		env:     env,
		endpoint: c.newEndpoint(endpointOptions{
			token:       settings["VIRDES_MCP_TOKEN"],
			humanSecret: settings["VNC_PASSWORD"],
		}),
	}
	desktop.screen, desktop.tools = desktop.endpoint.URL, desktop.endpoint.URL
	c.mu.Lock()
	c.desktops = append(c.desktops, desktop)
	c.mu.Unlock()
	return []byte(desktop.id + "\n"), nil, nil
}

func fakeName(args []string) string {
	for i, arg := range args {
		if arg == "--name" && i+1 < len(args) {
			return args[i+1]
		}
	}
	return "virdes-unknown"
}

func labelValue(args []string, prefix string) string {
	for i, arg := range args {
		if arg == "--label" && i+1 < len(args) && strings.HasPrefix(args[i+1], prefix+"=") {
			return strings.TrimPrefix(args[i+1], prefix+"=")
		}
	}
	return ""
}

// envLines turns the --env-file stdin of docker run into inspect Env entries.
func envLines(input string) []string {
	var env []string
	for _, line := range strings.Split(input, "\n") {
		if line != "" {
			env = append(env, line)
		}
	}
	return env
}

func (c *fakeCluster) changeState(key, name string) ([]byte, []byte, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, desktop := range c.desktops {
		if desktop.name != name {
			continue
		}
		switch key {
		case "start":
			desktop.running = true
			desktop.started = time.Now()
		case "stop":
			desktop.running = false
			desktop.finished = time.Now()
		case "rm":
			kept := c.desktops[:0]
			for _, other := range c.desktops {
				if other != desktop {
					kept = append(kept, other)
				}
			}
			c.desktops = kept
		}
		return []byte(name + "\n"), nil, nil
	}
	return nil, []byte("Error: No such container: " + name), errors.New("exit status 1")
}

// addDesktop puts a desktop that did not come from docker run into the cluster.
func (c *fakeCluster) addDesktop(t *testing.T, name, session, folder string, running bool, unlabelled bool, options endpointOptions) *fakeDesktop {
	t.Helper()
	endpoint := newDesktopEndpoint(t, options)
	desktop := &fakeDesktop{
		id: "id-" + name, name: name, session: session, folder: folder,
		image: "virdes:local", running: running,
		created: time.Now(), health: "healthy",
		env:    defaultEnv(),
		screen: endpoint.URL, tools: endpoint.URL, endpoint: endpoint,
		unlabelled: unlabelled,
	}
	if running {
		desktop.started = time.Now()
	} else {
		desktop.finished = time.Now()
	}
	c.mu.Lock()
	c.desktops = append(c.desktops, desktop)
	c.mu.Unlock()
	return desktop
}

func defaultEnv() []string {
	return []string{
		"VNC_PASSWORD=" + fakeHumanSecret,
		"CONTROL_TOKEN=" + fakeControlToken,
		"VIRDES_MCP_TOKEN=" + fakeMCPToken,
		"VIRDES_IDLE_STOP_SECONDS=900",
	}
}

// callsWith returns the recorded docker calls of one subcommand.
func (c *fakeCluster) callsWith(key string) []fakeCall {
	c.mu.Lock()
	defer c.mu.Unlock()
	var found []fakeCall
	for _, call := range c.calls {
		if callKey(dockerArgs(call.command)) == key {
			found = append(found, call)
		}
	}
	return found
}

// hasCallWith reports whether docker ran key with the given last argument.
func (c *fakeCluster) hasCallWith(key, argument string) bool {
	for _, call := range c.callsWith(key) {
		args := dockerArgs(call.command)
		if len(args) > 0 && args[len(args)-1] == argument {
			return true
		}
	}
	return false
}

// fakeDesktop is one container as docker inspect would describe it.
type fakeDesktop struct {
	id         string
	name       string
	session    string
	folder     string
	image      string
	running    bool
	created    time.Time
	started    time.Time
	finished   time.Time
	health     string
	screen     string
	tools      string
	env        []string
	endpoint   *desktopEndpoint
	unlabelled bool
}

func (d *fakeDesktop) document() map[string]any {
	state := map[string]any{
		"Running":    d.running,
		"ExitCode":   0,
		"StartedAt":  d.started.UTC().Format(time.RFC3339),
		"FinishedAt": d.finished.UTC().Format(time.RFC3339),
	}
	if d.health != "" {
		state["Health"] = map[string]any{"Status": d.health}
	}
	labels := map[string]string{}
	if d.unlabelled {
		labels["com.example.foreign"] = "1"
	} else {
		labels[labelDesktop] = "1"
		labels[labelSession] = d.session
		labels[labelFolder] = d.folder
	}
	ports := map[string]any{}
	if d.running {
		ports["8080/tcp"] = []map[string]string{{"HostPort": hostPort(d.screen)}}
		ports["8091/tcp"] = []map[string]string{{"HostPort": hostPort(d.tools)}}
	}
	return map[string]any{
		"Id":              d.id,
		"Name":            "/" + d.name,
		"Created":         d.created.UTC().Format(time.RFC3339),
		"State":           state,
		"Config":          map[string]any{"Image": d.image, "Env": d.env, "Labels": labels},
		"NetworkSettings": map[string]any{"Ports": ports},
	}
}

func hostPort(address string) string {
	if i := strings.LastIndex(address, ":"); i >= 0 {
		return address[i+1:]
	}
	return ""
}

// launcherHost is the host of a test: linux, docker on PATH, the fake runner.
func launcherHost(cluster *fakeCluster) host {
	return host{
		system:   "linux",
		lookPath: func(name string) (string, error) { return "/usr/bin/" + name, nil },
		run:      cluster.run,
	}
}

// noDockerHost has no docker anywhere.
func noDockerHost(cluster *fakeCluster) host {
	return host{
		system:   "linux",
		lookPath: func(string) (string, error) { return "", errors.New("not found") },
		run:      cluster.run,
	}
}

func testConfig() Config {
	return Config{Image: "virdes:local", IdleSeconds: 900, MaxRunning: 3, Session: "session-a", Folder: "/work"}
}

func newTestSession(cluster *fakeCluster, config Config) *Session {
	return &Session{config: config, host: launcherHost(cluster)}
}

// endpointOptions programs one desktop's HTTP answers. Everything is fixed
// before the server starts, so handlers never race the test.
type endpointOptions struct {
	token          string // the desktop's VIRDES_MCP_TOKEN; empty means fakeMCPToken
	humanSecret    string // the desktop's VNC_PASSWORD; empty means fakeHumanSecret
	healthBody     string
	healthStatus   int
	ticket         string
	ticketStatus   int
	files          map[string]fileResponse
	toolHandler    func(ctx context.Context, request *mcp.CallToolRequest) (*mcp.CallToolResult, error)
	browserHandler func(ctx context.Context, request *mcp.CallToolRequest) (*mcp.CallToolResult, error)
	playwrightDown int32 // the first N initialize requests to /playwright/mcp answer 502
}

type fileResponse struct {
	body   []byte
	status int
}

// desktopEndpoint is the HTTP side of one fake desktop: the control API
// routes, the downloads, and the two MCP listeners behind the bearer token.
type desktopEndpoint struct {
	URL string

	listener *trackedListener
	server   *http.Server

	options        endpointOptions
	playwrightLeft atomic.Int32

	mu         sync.Mutex
	initParams [][]byte     // capabilities of each initialize on /mcp
	ticketHits atomic.Int32 // POST /api/v1/embed/tickets seen
}

func newDesktopEndpoint(t *testing.T, options endpointOptions) *desktopEndpoint {
	t.Helper()
	if options.healthBody == "" {
		options.healthBody = "{}"
	}
	if options.healthStatus == 0 {
		options.healthStatus = http.StatusOK
	}
	if options.ticket == "" {
		options.ticket = "ticket-1"
	}
	if options.ticketStatus == 0 {
		options.ticketStatus = http.StatusOK
	}
	endpoint := &desktopEndpoint{options: options}
	endpoint.playwrightLeft.Store(options.playwrightDown)

	schema := json.RawMessage(`{"type":"object","additionalProperties":true}`)
	desktop := mcp.NewServer(&mcp.Implementation{Name: "fake-desktop", Version: "1"}, nil)
	desktop.AddTool(&mcp.Tool{Name: "echo", Description: "echo arguments back", InputSchema: schema}, endpoint.toolCall(options.toolHandler))
	desktop.AddTool(&mcp.Tool{Name: "desktop_kill", Description: "stop the desktop in the middle of the call", InputSchema: schema},
		func(ctx context.Context, request *mcp.CallToolRequest) (*mcp.CallToolResult, error) {
			endpoint.Kill()
			return nil, errors.New("the desktop is gone")
		})
	browser := mcp.NewServer(&mcp.Implementation{Name: "fake-browser", Version: "1"}, nil)
	browser.AddTool(&mcp.Tool{Name: "browser_echo", Description: "echo arguments back", InputSchema: schema}, endpoint.toolCall(options.browserHandler))

	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"status":"ok"}`))
	})
	mux.HandleFunc("/api/v1/health", endpoint.health)
	mux.HandleFunc("/api/v1/embed/tickets", endpoint.tickets)
	mux.HandleFunc("/api/v1/recordings/", endpoint.file)
	mux.HandleFunc("/api/v1/screenshots/", endpoint.file)
	mux.Handle("/mcp", endpoint.gate(desktop, false))
	mux.Handle("/playwright/mcp", endpoint.gate(browser, true))

	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	endpoint.listener = &trackedListener{Listener: listener, conns: map[net.Conn]bool{}}
	endpoint.server = &http.Server{Handler: mux}
	endpoint.URL = "http://" + listener.Addr().String()
	go func() { _ = endpoint.server.Serve(endpoint.listener) }()
	t.Cleanup(endpoint.close)
	return endpoint
}

// toolCall adapts a nil handler to the default echo answer.
func (e *desktopEndpoint) toolCall(handler func(context.Context, *mcp.CallToolRequest) (*mcp.CallToolResult, error)) mcp.ToolHandler {
	if handler != nil {
		return handler
	}
	return func(ctx context.Context, request *mcp.CallToolRequest) (*mcp.CallToolResult, error) {
		return &mcp.CallToolResult{Content: []mcp.Content{
			&mcp.TextContent{Text: "answer: " + string(request.Params.Arguments)},
		}}, nil
	}
}

// gate requires the bearer token and watches the MCP handshake.
func (e *desktopEndpoint) gate(server *mcp.Server, browser bool) http.Handler {
	inner := mcp.NewStreamableHTTPHandler(
		func(*http.Request) *mcp.Server { return server },
		&mcp.StreamableHTTPOptions{Stateless: true},
	)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+e.bearerToken() {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		if r.Method == http.MethodPost {
			body, _ := io.ReadAll(r.Body)
			r.Body = io.NopCloser(bytes.NewReader(body))
			for _, params := range handshakeParamsOf(body) {
				if browser {
					if e.playwrightLeft.Add(-1) >= 0 {
						w.WriteHeader(http.StatusBadGateway)
						return
					}
				} else {
					e.mu.Lock()
					e.initParams = append(e.initParams, params)
					e.mu.Unlock()
				}
			}
		}
		inner.ServeHTTP(w, r)
	})
}

// handshakeParamsOf returns the params of every handshake request in a
// JSON-RPC body, which may be a single message or a batch. The SDK calls the
// opening request initialize or server/discover depending on the protocol.
func handshakeParamsOf(body []byte) []json.RawMessage {
	isHandshake := func(method string) bool {
		return method == "initialize" || method == "server/discover"
	}
	var message struct {
		Method string          `json:"method"`
		Params json.RawMessage `json:"params"`
	}
	if json.Unmarshal(body, &message) == nil && isHandshake(message.Method) {
		return []json.RawMessage{message.Params}
	}
	var batch []struct {
		Method string          `json:"method"`
		Params json.RawMessage `json:"params"`
	}
	if json.Unmarshal(body, &batch) == nil {
		var found []json.RawMessage
		for _, entry := range batch {
			if isHandshake(entry.Method) {
				found = append(found, entry.Params)
			}
		}
		return found
	}
	return nil
}

// initializeParams returns the initialize params seen on /mcp.
func (e *desktopEndpoint) initializeParams() [][]byte {
	e.mu.Lock()
	defer e.mu.Unlock()
	return append([][]byte{}, e.initParams...)
}

func (e *desktopEndpoint) bearerToken() string {
	if e.options.token != "" {
		return e.options.token
	}
	return fakeMCPToken
}

func (e *desktopEndpoint) humanToken() string {
	if e.options.humanSecret != "" {
		return e.options.humanSecret
	}
	return fakeHumanSecret
}

func (e *desktopEndpoint) health(w http.ResponseWriter, r *http.Request) {
	w.WriteHeader(e.options.healthStatus)
	_, _ = w.Write([]byte(e.options.healthBody))
}

func (e *desktopEndpoint) tickets(w http.ResponseWriter, r *http.Request) {
	e.ticketHits.Add(1)
	if r.Header.Get("X-Human-Control-Token") != e.humanToken() {
		w.WriteHeader(http.StatusUnauthorized)
		return
	}
	w.WriteHeader(e.options.ticketStatus)
	_, _ = w.Write([]byte(`{"ticket":"` + e.options.ticket + `"}`))
}

func (e *desktopEndpoint) file(w http.ResponseWriter, r *http.Request) {
	if r.Header.Get("Authorization") != "Bearer "+e.bearerToken() {
		w.WriteHeader(http.StatusUnauthorized)
		return
	}
	if saved, ok := e.options.files[r.URL.Path]; ok {
		status := saved.status
		if status == 0 {
			status = http.StatusOK
		}
		w.WriteHeader(status)
		_, _ = w.Write(saved.body)
		return
	}
	w.WriteHeader(http.StatusNotFound)
}

// Kill closes the listener and every connection at once: the desktop is gone
// for new dials and for calls in flight, like a stopped container.
func (e *desktopEndpoint) Kill() {
	e.listener.kill()
}

func (e *desktopEndpoint) close() {
	e.listener.kill()
	_ = e.server.Close()
}

// trackedListener counts the connections it accepted so Kill can drop them.
type trackedListener struct {
	net.Listener
	mu     sync.Mutex
	conns  map[net.Conn]bool
	killed bool
}

func (l *trackedListener) Accept() (net.Conn, error) {
	conn, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	tracked := &trackedConn{Conn: conn, listener: l}
	l.mu.Lock()
	if l.killed {
		l.mu.Unlock()
		_ = conn.Close()
		return nil, errors.New("listener is closed")
	}
	l.conns[tracked] = true
	l.mu.Unlock()
	return tracked, nil
}

func (l *trackedListener) kill() {
	l.mu.Lock()
	if l.killed {
		l.mu.Unlock()
		return
	}
	l.killed = true
	conns := make([]net.Conn, 0, len(l.conns))
	for conn := range l.conns {
		conns = append(conns, conn)
	}
	l.mu.Unlock()
	// The listener goes first: once it is closed a new dial is refused, so a
	// check that runs after the kill cannot squeeze through the backlog.
	_ = l.Listener.Close()
	for _, conn := range conns {
		_ = conn.Close()
	}
}

type trackedConn struct {
	net.Conn
	listener *trackedListener
	once     sync.Once
}

func (c *trackedConn) Close() error {
	c.once.Do(func() {
		c.listener.mu.Lock()
		delete(c.listener.conns, c)
		c.listener.mu.Unlock()
	})
	return c.Conn.Close()
}
