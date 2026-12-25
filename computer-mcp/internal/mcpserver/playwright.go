package mcpserver

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"strings"
	"time"

	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

// playwrightBackend is the slice of the VirDes control client the Playwright
// proxy needs: the authoritative control-lease read that gates browser
// operations, and the desktop launcher used to cold-start the shared
// Chromium when no browser is running yet.
type playwrightBackend interface {
	Lease(ctx context.Context) (virdes.LeaseState, error)
	OpenURL(ctx context.Context, target string) ([]byte, error)
	NoteActivity(ctx context.Context) error
}

const (
	// playwrightMaxBodyBytes bounds a single JSON-RPC POST; MCP messages are
	// small and the pinned upstream does not support batching.
	playwrightMaxBodyBytes = 1 << 20

	// cdpProbeTimeout bounds each loopback DevTools readiness check.
	cdpProbeTimeout = 2 * time.Second
	// browserStartWait bounds the post-launch wait for the DevTools endpoint
	// to answer after the desktop launcher spawned Chromium.
	browserStartWait = 5 * time.Second
	cdpPollInterval  = 200 * time.Millisecond

	// activityNoteTimeout bounds each recording activity note; the note is
	// best-effort and must never stall a browser tool call.
	activityNoteTimeout = time.Second

	// playwrightStartPage is the local page the desktop launcher opens when
	// the proxy cold-starts the shared browser for a Playwright session.
	playwrightStartPage = "http://127.0.0.1:8080/start-page/index.html"
)

// JSON-RPC error codes for responses the proxy generates itself.
const (
	jsonRPCParseError     = -32700
	jsonRPCInvalidRequest = -32600
	// jsonRPCServerError is the implementation-defined server-error slot;
	// admission and startup failures use it so MCP clients surface the
	// message instead of an HTTP status.
	jsonRPCServerError = -32000
)

// playwrightOpenMethods are the protocol-level messages that never touch the
// browser and stay reachable while a human holds the desktop lease.
var playwrightOpenMethods = map[string]bool{
	"initialize":                true,
	"notifications/initialized": true,
	"ping":                      true,
	"tools/list":                true,
	"notifications/cancelled":   true,
}

type playwrightDenial struct {
	message     string
	unavailable bool
}

type playwrightProxy struct {
	proxy     *httputil.ReverseProxy
	backend   playwrightBackend
	agentID   string
	cdpURL    string
	cdpClient *http.Client
	logs      privateLogs
	// startSem serializes browser cold starts; capacity one makes the second
	// contender wait for the first launch and then re-check readiness.
	startSem chan struct{}
	// Timeouts are fields so tests can shrink them.
	browserStartWait time.Duration
	cdpPollInterval  time.Duration
}

// NewPlaywrightProxy returns an http.Handler that admits Streamable HTTP MCP
// traffic on behalf of the pinned Playwright MCP upstream while enforcing the
// desktop control lease. Browser-touching requests are refused while a human
// (or another agent) holds the lease; protocol discovery and the initialize
// handshake always pass. The upstream owns sessions and lifecycle.
func NewPlaywrightProxy(upstream, cdp *url.URL, backend playwrightBackend, agentID string) http.Handler {
	p := &playwrightProxy{
		backend:          backend,
		agentID:          agentID,
		cdpURL:           strings.TrimRight(cdp.String(), "/") + "/json/version",
		cdpClient:        &http.Client{Timeout: cdpProbeTimeout},
		startSem:         make(chan struct{}, 1),
		browserStartWait: browserStartWait,
		cdpPollInterval:  cdpPollInterval,
	}
	p.proxy = &httputil.ReverseProxy{
		Rewrite: func(pr *httputil.ProxyRequest) {
			pr.SetURL(upstream)
			pr.Out.URL.Path = "/mcp"
			pr.Out.URL.RawPath = ""
			// The pinned upstream allow-lists the Host header derived from
			// its own bind address; present that host instead of the
			// external listener's so the check passes.
			pr.Out.Host = playwrightUpstreamHost(upstream)
			pr.Out.Header.Del("Authorization")
			pr.Out.Header.Del("Cookie")
		},
		FlushInterval:  -1,
		ModifyResponse: p.withholdPrivateResult,
		ErrorHandler: func(w http.ResponseWriter, _ *http.Request, err error) {
			log.Printf("playwright proxy: upstream request failed: %v", err)
			writeAPIError(w, http.StatusBadGateway, "PLAYWRIGHT_UPSTREAM", "Playwright MCP upstream is unavailable")
		},
	}
	return p
}

// playwrightUpstreamHost returns the Host header value the pinned Playwright
// MCP upstream accepts. It allow-lists the host derived from its bind
// address with loopback and wildcard addresses normalized to "localhost", so
// a loopback upstream URL must be presented under that name.
func playwrightUpstreamHost(upstream *url.URL) string {
	switch upstream.Hostname() {
	case "127.0.0.1", "::1", "0.0.0.0", "::":
		if port := upstream.Port(); port != "" {
			return net.JoinHostPort("localhost", port)
		}
		return "localhost"
	}
	return upstream.Host
}

func (p *playwrightProxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodGet:
		// The standalone SSE stream is long-lived; the listener's write
		// timeout must not cut it. Clearing is per-response only.
		_ = http.NewResponseController(w).SetWriteDeadline(time.Time{})
		p.proxy.ServeHTTP(w, r)
	case http.MethodPost:
		p.servePost(w, r)
	case http.MethodDelete:
		p.serveDelete(w, r)
	default:
		w.Header().Set("Allow", "GET, POST, DELETE")
		writeAPIError(w, http.StatusMethodNotAllowed, "METHOD_NOT_ALLOWED", "only GET, POST, and DELETE are supported")
	}
}

func (p *playwrightProxy) serveDelete(w http.ResponseWriter, r *http.Request) {
	if denial := p.leaseDenial(r.Context()); denial != nil {
		status := http.StatusConflict
		code := "CONTROL_CONFLICT"
		if denial.unavailable {
			status = http.StatusServiceUnavailable
			code = "LEASE_UNAVAILABLE"
		}
		writeAPIError(w, status, code, denial.message)
		return
	}
	p.proxy.ServeHTTP(w, r)
}

func (p *playwrightProxy) servePost(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, playwrightMaxBodyBytes)
	raw, err := io.ReadAll(r.Body)
	if err != nil {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			writeRPCError(w, http.StatusRequestEntityTooLarge, nil, jsonRPCInvalidRequest, "request body exceeds the 1 MiB limit")
		} else {
			writeRPCError(w, http.StatusBadRequest, nil, jsonRPCParseError, "could not read request body")
		}
		return
	}

	var message map[string]json.RawMessage
	if err := json.Unmarshal(raw, &message); err != nil {
		var syntax *json.SyntaxError
		if errors.As(err, &syntax) {
			writeRPCError(w, http.StatusBadRequest, nil, jsonRPCParseError, "Parse error")
		} else {
			writeRPCError(w, http.StatusBadRequest, nil, jsonRPCInvalidRequest, "Invalid Request")
		}
		return
	}
	if message == nil {
		writeRPCError(w, http.StatusBadRequest, nil, jsonRPCInvalidRequest, "Invalid Request")
		return
	}

	methodRaw, hasMethod := message["method"]
	if !hasMethod {
		// A JSON-RPC response to a server-initiated request carries id plus
		// result XOR error and no method; forward it untouched.
		_, hasResult := message["result"]
		_, hasError := message["error"]
		_, hasID := message["id"]
		if hasID && hasResult != hasError {
			p.forward(w, r, raw)
			return
		}
		writeRPCError(w, http.StatusBadRequest, rpcResponseID(message), jsonRPCInvalidRequest, "Invalid Request")
		return
	}

	var method string
	if err := json.Unmarshal(methodRaw, &method); err != nil || method == "" {
		writeRPCError(w, http.StatusBadRequest, rpcResponseID(message), jsonRPCInvalidRequest, "Invalid Request: method must be a non-empty string")
		return
	}

	if !playwrightOpenMethods[method] {
		if denial := p.leaseDenial(r.Context()); denial != nil {
			writeRPCError(w, http.StatusOK, rpcResponseID(message), jsonRPCServerError, denial.message)
			return
		}
		if method == "tools/call" {
			if err := p.ensureBrowser(r.Context()); err != nil {
				writeRPCError(w, http.StatusOK, rpcResponseID(message), jsonRPCServerError, err.Error())
				return
			}
			// Readiness probes and queued cold starts take long enough for
			// control to change hands; re-check before forwarding.
			state, denial := p.lease(r.Context())
			if denial == nil {
				denial = p.logs.admit(toolName(message), state.Takeovers)
			}
			if denial != nil {
				writeRPCError(w, http.StatusOK, rpcResponseID(message), jsonRPCServerError, denial.message)
				return
			}
			r = r.WithContext(context.WithValue(r.Context(), browserCallKey{}, browserCall{
				id: rpcResponseID(message), takeovers: state.Takeovers,
			}))
		}
	}

	if method == "tools/call" {
		// Browser tool calls act on the desktop outside /api/v1/input; mark
		// the recording timeline before and after the forwarded call. The
		// post-call note runs off the response path.
		p.noteActivity(r.Context())
		p.forward(w, r, raw)
		go p.noteActivity(r.Context())
		return
	}

	p.forward(w, r, raw)
}

// noteActivity records one activity marker on the desktop recording. Each
// call gets its own short timeout detached from the request lifecycle so a
// slow or dead desktop cannot stall or fail the proxied call.
func (p *playwrightProxy) noteActivity(ctx context.Context) {
	noteCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), activityNoteTimeout)
	defer cancel()
	if err := p.backend.NoteActivity(noteCtx); err != nil {
		log.Printf("playwright proxy: activity note failed: %v", err)
	}
}

// forward restores the buffered body and hands the request to the pinned
// upstream. The upstream owns sessions, protocol versioning, and lifecycle.
func (p *playwrightProxy) forward(w http.ResponseWriter, r *http.Request, raw []byte) {
	r.Body = io.NopCloser(bytes.NewReader(raw))
	r.ContentLength = int64(len(raw))
	r.TransferEncoding = nil
	p.proxy.ServeHTTP(w, r)
}

func (p *playwrightProxy) leaseDenial(ctx context.Context) *playwrightDenial {
	_, denial := p.lease(ctx)
	return denial
}

func (p *playwrightProxy) lease(ctx context.Context) (virdes.LeaseState, *playwrightDenial) {
	state, err := p.backend.Lease(ctx)
	if err != nil {
		return state, &playwrightDenial{
			message:     "desktop control state is unavailable; browser operations are disabled",
			unavailable: true,
		}
	}
	switch state.Owner {
	case "none":
		return state, nil
	case "agent":
		if state.OwnerID == p.agentID {
			return state, nil
		}
		return state, &playwrightDenial{message: "Another agent currently controls the desktop. Retry after it releases control."}
	case "human":
		return state, &playwrightDenial{message: humanHasBrowser}
	default:
		return state, &playwrightDenial{
			message:     "desktop control state is unavailable; browser operations are disabled",
			unavailable: true,
		}
	}
}

// ensureBrowser makes sure the shared Chromium is running before a browser
// tool call reaches the upstream. The first tools/call on a cold desktop
// launches the visible browser through the same desktop launcher apps/open
// uses, so Playwright and the desktop always share one browser.
func (p *playwrightProxy) ensureBrowser(ctx context.Context) error {
	if p.cdpReady(ctx) {
		return nil
	}
	select {
	case p.startSem <- struct{}{}:
		defer func() { <-p.startSem }()
	case <-ctx.Done():
		return ctx.Err()
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	// A queued request may have finished the launch while this one waited.
	if p.cdpReady(ctx) {
		return nil
	}
	// The lease is re-read before launching: a human claim that landed while
	// this request queued must stop the cold start.
	if denial := p.leaseDenial(ctx); denial != nil {
		return errors.New(denial.message)
	}
	if _, err := p.backend.OpenURL(ctx, playwrightStartPage); err != nil {
		return fmt.Errorf("desktop browser failed to start: %w", err)
	}
	if err := p.waitCDP(ctx); err != nil {
		return err
	}
	return nil
}

// cdpReady reports whether the shared browser answers its loopback DevTools
// endpoint. A 200 from /json/version means Chromium is up and attachable.
func (p *playwrightProxy) cdpReady(ctx context.Context) bool {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, p.cdpURL, nil)
	if err != nil {
		return false
	}
	response, err := p.cdpClient.Do(request)
	if err != nil {
		return false
	}
	defer response.Body.Close()
	_, _ = io.Copy(io.Discard, io.LimitReader(response.Body, 4<<10))
	return response.StatusCode == http.StatusOK
}

func (p *playwrightProxy) waitCDP(ctx context.Context) error {
	deadline := time.Now().Add(p.browserStartWait)
	for {
		if p.cdpReady(ctx) {
			return nil
		}
		remaining := time.Until(deadline)
		if remaining <= 0 {
			return errors.New("desktop browser did not expose its debugging endpoint in time")
		}
		wait := p.cdpPollInterval
		if remaining < wait {
			wait = remaining
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(wait):
		}
	}
}

// rpcResponseID echoes the request id back so the client can match the
// error; a missing id marshals as null.
func rpcResponseID(message map[string]json.RawMessage) json.RawMessage {
	return message["id"]
}

type jsonRPCErrorBody struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id"`
	Error   *jsonRPCError   `json:"error"`
}

type jsonRPCError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
}

// writeRPCError answers a JSON-RPC message with a protocol-level error. The
// status distinguishes transport-level rejection (400/413) from an admitted
// request that failed during admission (200, so SDKs surface the message).
func writeRPCError(w http.ResponseWriter, status int, id json.RawMessage, code int, message string) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	body, err := json.Marshal(jsonRPCErrorBody{
		JSONRPC: "2.0",
		ID:      id,
		Error:   &jsonRPCError{Code: code, Message: message},
	})
	if err != nil {
		return
	}
	_, _ = w.Write(body)
}

func writeAPIError(w http.ResponseWriter, status int, code, message string) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	body, _ := json.Marshal(map[string]any{"error": map[string]any{"code": code, "message": message}})
	_, _ = w.Write(body)
}
