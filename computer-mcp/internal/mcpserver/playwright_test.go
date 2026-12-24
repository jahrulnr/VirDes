package mcpserver

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/relay-ai/desktop/computer-mcp/internal/relay"
)

type fakePlaywrightBackend struct {
	mu         sync.Mutex
	leaseFn    func() (relay.LeaseState, error)
	openFn     func(target string) ([]byte, error)
	noteFn     func() error
	openCalls  []string
	leaseCalls int
	noteCalls  int
}

func (f *fakePlaywrightBackend) Lease(context.Context) (relay.LeaseState, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.leaseCalls++
	if f.leaseFn != nil {
		return f.leaseFn()
	}
	return relay.LeaseState{Owner: "none"}, nil
}

func (f *fakePlaywrightBackend) OpenURL(_ context.Context, target string) ([]byte, error) {
	f.mu.Lock()
	f.openCalls = append(f.openCalls, target)
	openFn := f.openFn
	f.mu.Unlock()
	if openFn != nil {
		return openFn(target)
	}
	return []byte(`{"ok":true}`), nil
}

func (f *fakePlaywrightBackend) NoteActivity(context.Context) error {
	f.mu.Lock()
	f.noteCalls++
	noteFn := f.noteFn
	f.mu.Unlock()
	if noteFn != nil {
		return noteFn()
	}
	return nil
}

func (f *fakePlaywrightBackend) opens() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.openCalls...)
}

func (f *fakePlaywrightBackend) notes() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.noteCalls
}

// rpcUpstream records every request it receives and answers with a JSON-RPC
// result echoing the request id.
type rpcUpstream struct {
	mu       sync.Mutex
	count    int
	lastPath string
	lastBody string
	lastHost string
	headers  http.Header
}

func (u *rpcUpstream) handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		u.mu.Lock()
		u.count++
		u.lastPath = r.URL.Path
		u.lastBody = string(body)
		u.lastHost = r.Host
		u.headers = r.Header.Clone()
		u.mu.Unlock()

		var message map[string]json.RawMessage
		_ = json.Unmarshal(body, &message)
		id := message["id"]
		if id == nil {
			id = json.RawMessage("null")
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"result":{"ok":true}}`, id)
	})
}

func (u *rpcUpstream) requests() int {
	u.mu.Lock()
	defer u.mu.Unlock()
	return u.count
}

func newPlaywrightTestProxy(t *testing.T, backend *fakePlaywrightBackend, upstream, cdp http.Handler) (*playwrightProxy, *httptest.Server) {
	t.Helper()
	upstreamServer := httptest.NewServer(upstream)
	t.Cleanup(upstreamServer.Close)
	cdpServer := httptest.NewServer(cdp)
	t.Cleanup(cdpServer.Close)

	upstreamURL, err := url.Parse(upstreamServer.URL)
	if err != nil {
		t.Fatal(err)
	}
	cdpURL, err := url.Parse(cdpServer.URL)
	if err != nil {
		t.Fatal(err)
	}
	proxy := NewPlaywrightProxy(upstreamURL, cdpURL, backend, "coddy-agent").(*playwrightProxy)
	proxy.browserStartWait = 300 * time.Millisecond
	proxy.cdpPollInterval = 10 * time.Millisecond
	server := httptest.NewServer(proxy)
	t.Cleanup(server.Close)
	return proxy, server
}

func cdpReadyHandler(ready *atomic.Bool) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/json/version" && ready.Load() {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"Browser":"Chrome/153.0.0.0"}`))
			return
		}
		w.WriteHeader(http.StatusServiceUnavailable)
	})
}

func postJSON(t *testing.T, url, body string, headers map[string]string) *http.Response {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, url, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	for key, value := range headers {
		req.Header.Set(key, value)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	return resp
}

func readRPCError(t *testing.T, resp *http.Response) jsonRPCErrorBody {
	t.Helper()
	defer resp.Body.Close()
	var body jsonRPCErrorBody
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil {
		t.Fatalf("decode error response: %v", err)
	}
	return body
}

func TestPlaywrightProxyForwardsOpenMethodsDuringHumanLease(t *testing.T) {
	backend := &fakePlaywrightBackend{leaseFn: func() (relay.LeaseState, error) {
		return relay.LeaseState{Owner: "human", OwnerID: "session-1"}, nil
	}}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	for _, method := range []string{
		"initialize",
		"notifications/initialized",
		"ping",
		"tools/list",
		"notifications/cancelled",
	} {
		body := fmt.Sprintf(`{"jsonrpc":"2.0","id":1,"method":%q}`, method)
		if strings.HasPrefix(method, "notifications/") {
			body = fmt.Sprintf(`{"jsonrpc":"2.0","method":%q}`, method)
		}
		resp := postJSON(t, server.URL+"/playwright/mcp", body, nil)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("%s returned %d during human lease", method, resp.StatusCode)
		}
		resp.Body.Close()
	}
	if upstream.requests() != 5 {
		t.Fatalf("upstream saw %d requests, want 5", upstream.requests())
	}
}

func TestPlaywrightProxyDeniesBrowserCallDuringHumanLease(t *testing.T) {
	backend := &fakePlaywrightBackend{leaseFn: func() (relay.LeaseState, error) {
		return relay.LeaseState{Owner: "human", OwnerID: "session-1"}, nil
	}}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	proxy, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":42,"method":"tools/call","params":{"name":"browser_navigate","arguments":{"url":"https://example.com"}}}`,
		nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	body := readRPCError(t, resp)
	if body.Error == nil || body.Error.Code != jsonRPCServerError {
		t.Fatalf("error = %+v", body.Error)
	}
	if body.Error.Message != "A human currently controls the desktop. Retry after the human releases control." {
		t.Fatalf("message = %q", body.Error.Message)
	}
	if string(body.ID) != "42" {
		t.Fatalf("id = %s, want 42", body.ID)
	}
	if upstream.requests() != 0 {
		t.Fatalf("upstream was contacted %d times despite denial", upstream.requests())
	}
	if opens := backend.opens(); len(opens) != 0 {
		t.Fatalf("OpenURL called %v despite denial", opens)
	}
	_ = proxy
}

func TestPlaywrightProxyDeniesOtherAgentAndAllowsSameAgent(t *testing.T) {
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	cdpReady.Store(true)

	// Another agent holding the lease is denied.
	backend := &fakePlaywrightBackend{leaseFn: func() (relay.LeaseState, error) {
		return relay.LeaseState{Owner: "agent", OwnerID: "other-agent"}, nil
	}}
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))
	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}`,
		nil)
	body := readRPCError(t, resp)
	if body.Error == nil || !strings.Contains(body.Error.Message, "Another agent") {
		t.Fatalf("error = %+v", body.Error)
	}
	if upstream.requests() != 0 {
		t.Fatalf("upstream contacted during other-agent lease")
	}

	// The configured agent identity is admitted.
	backend.leaseFn = func() (relay.LeaseState, error) {
		return relay.LeaseState{Owner: "agent", OwnerID: "coddy-agent"}, nil
	}
	resp = postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":10,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}`,
		nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("same-agent status = %d", resp.StatusCode)
	}
	var result struct {
		Result json.RawMessage `json:"result"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if upstream.requests() != 1 {
		t.Fatalf("upstream saw %d requests, want 1", upstream.requests())
	}
}

func TestPlaywrightProxyFailsClosedWhenLeaseUnavailable(t *testing.T) {
	backend := &fakePlaywrightBackend{leaseFn: func() (relay.LeaseState, error) {
		return relay.LeaseState{}, fmt.Errorf("control API down")
	}}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}`,
		nil)
	body := readRPCError(t, resp)
	if body.Error == nil || !strings.Contains(body.Error.Message, "unavailable") {
		t.Fatalf("error = %+v", body.Error)
	}
	if upstream.requests() != 0 {
		t.Fatalf("upstream contacted while lease state unavailable")
	}

	// Protocol discovery does not depend on the lease read.
	resp = postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":4,"method":"tools/list"}`,
		nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("tools/list status = %d", resp.StatusCode)
	}
	resp.Body.Close()
	if upstream.requests() != 1 {
		t.Fatalf("upstream saw %d requests, want 1", upstream.requests())
	}
}

func TestPlaywrightProxyRejectsMalformedBodies(t *testing.T) {
	backend := &fakePlaywrightBackend{}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	cases := []struct {
		name       string
		body       string
		wantStatus int
		wantCode   int
	}{
		{"invalid json", `{"jsonrpc":`, http.StatusBadRequest, jsonRPCParseError},
		{"batch array", `[{"jsonrpc":"2.0","id":1,"method":"ping"}]`, http.StatusBadRequest, jsonRPCInvalidRequest},
		{"null", `null`, http.StatusBadRequest, jsonRPCInvalidRequest},
		{"scalar", `42`, http.StatusBadRequest, jsonRPCInvalidRequest},
		{"missing method and result", `{"jsonrpc":"2.0","id":5}`, http.StatusBadRequest, jsonRPCInvalidRequest},
		{"non-string method", `{"jsonrpc":"2.0","id":6,"method":123}`, http.StatusBadRequest, jsonRPCInvalidRequest},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			resp := postJSON(t, server.URL+"/playwright/mcp", tc.body, nil)
			if resp.StatusCode != tc.wantStatus {
				t.Fatalf("status = %d, want %d", resp.StatusCode, tc.wantStatus)
			}
			body := readRPCError(t, resp)
			if body.Error == nil || body.Error.Code != tc.wantCode {
				t.Fatalf("error = %+v, want code %d", body.Error, tc.wantCode)
			}
		})
	}
	if upstream.requests() != 0 {
		t.Fatalf("upstream contacted %d times for malformed bodies", upstream.requests())
	}
}

func TestPlaywrightProxyRejectsOversizedBody(t *testing.T) {
	backend := &fakePlaywrightBackend{}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	padding := strings.Repeat("x", playwrightMaxBodyBytes)
	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{"pad":"`+padding+`"}}}`,
		nil)
	if resp.StatusCode != http.StatusRequestEntityTooLarge {
		t.Fatalf("status = %d, want 413", resp.StatusCode)
	}
	body := readRPCError(t, resp)
	if body.Error == nil {
		t.Fatal("expected JSON-RPC error body")
	}
	if upstream.requests() != 0 {
		t.Fatalf("upstream contacted for oversized body")
	}
}

func TestPlaywrightProxyForwardsServerResponse(t *testing.T) {
	backend := &fakePlaywrightBackend{leaseFn: func() (relay.LeaseState, error) {
		return relay.LeaseState{Owner: "human", OwnerID: "session-1"}, nil
	}}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	// A response to a server-initiated request has no method; it passes even
	// while a human holds the lease.
	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":"srv-1","result":{"roots":[]}}`,
		nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d", resp.StatusCode)
	}
	resp.Body.Close()
	if upstream.requests() != 1 {
		t.Fatalf("upstream saw %d requests, want 1", upstream.requests())
	}
}

func TestPlaywrightProxyDeleteGating(t *testing.T) {
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool

	// Human lease blocks session termination with 409.
	backend := &fakePlaywrightBackend{leaseFn: func() (relay.LeaseState, error) {
		return relay.LeaseState{Owner: "human", OwnerID: "session-1"}, nil
	}}
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))
	req, _ := http.NewRequest(http.MethodDelete, server.URL+"/playwright/mcp", nil)
	req.Header.Set("Mcp-Session-Id", "sess-1")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("DELETE during human lease = %d, want 409", resp.StatusCode)
	}
	resp.Body.Close()
	if upstream.requests() != 0 {
		t.Fatalf("upstream contacted for denied DELETE")
	}

	// Lease backend down fails closed with 503.
	backend.leaseFn = func() (relay.LeaseState, error) {
		return relay.LeaseState{}, fmt.Errorf("control API down")
	}
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("DELETE with lease down = %d, want 503", resp.StatusCode)
	}
	resp.Body.Close()

	// Free lease forwards the DELETE.
	backend.leaseFn = func() (relay.LeaseState, error) {
		return relay.LeaseState{Owner: "none"}, nil
	}
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("DELETE with free lease = %d", resp.StatusCode)
	}
	resp.Body.Close()
	if upstream.requests() != 1 {
		t.Fatalf("upstream saw %d requests, want 1", upstream.requests())
	}
}

func TestPlaywrightProxyRejectsOtherMethods(t *testing.T) {
	backend := &fakePlaywrightBackend{}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	for _, method := range []string{http.MethodPut, http.MethodOptions, http.MethodHead, http.MethodPatch} {
		req, _ := http.NewRequest(method, server.URL+"/playwright/mcp", nil)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		if resp.StatusCode != http.StatusMethodNotAllowed {
			t.Fatalf("%s = %d, want 405", method, resp.StatusCode)
		}
		if allow := resp.Header.Get("Allow"); allow != "GET, POST, DELETE" {
			t.Fatalf("%s Allow = %q", method, allow)
		}
		resp.Body.Close()
	}
	if upstream.requests() != 0 {
		t.Fatalf("upstream contacted for unsupported methods")
	}
}

func TestPlaywrightProxyStripsCredentialsAndPreservesSessionHeaders(t *testing.T) {
	backend := &fakePlaywrightBackend{}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	cdpReady.Store(true)
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	body := `{"jsonrpc":"2.0","id":77,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}`
	resp := postJSON(t, server.URL+"/playwright/mcp", body, map[string]string{
		"Authorization":        "Bearer super-secret",
		"Cookie":               "session=abc",
		"Mcp-Session-Id":       "sess-xyz",
		"Mcp-Protocol-Version": "2025-03-26",
		"Accept":               "application/json, text/event-stream",
		"X-Custom-Should-Pass": "yes",
	})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d", resp.StatusCode)
	}
	resp.Body.Close()

	upstream.mu.Lock()
	defer upstream.mu.Unlock()
	if upstream.lastPath != "/mcp" {
		t.Fatalf("upstream path = %q, want /mcp", upstream.lastPath)
	}
	if upstream.lastBody != body {
		t.Fatalf("upstream body = %q", upstream.lastBody)
	}
	if got := upstream.headers.Get("Mcp-Session-Id"); got != "sess-xyz" {
		t.Fatalf("session id = %q", got)
	}
	if got := upstream.headers.Get("Mcp-Protocol-Version"); got != "2025-03-26" {
		t.Fatalf("protocol version = %q", got)
	}
	if got := upstream.headers.Get("Authorization"); got != "" {
		t.Fatalf("Authorization leaked upstream: %q", got)
	}
	if got := upstream.headers.Get("Cookie"); got != "" {
		t.Fatalf("Cookie leaked upstream: %q", got)
	}
	if got := upstream.headers.Get("X-Custom-Should-Pass"); got != "yes" {
		t.Fatalf("custom header = %q", got)
	}
}

func TestPlaywrightProxyRewritesHostForUpstreamAllowlist(t *testing.T) {
	backend := &fakePlaywrightBackend{}
	upstream := &rpcUpstream{}
	upstreamServer := httptest.NewServer(upstream.handler())
	defer upstreamServer.Close()
	upstreamURL, err := url.Parse(upstreamServer.URL)
	if err != nil {
		t.Fatal(err)
	}
	cdpServer := httptest.NewServer(cdpReadyHandler(new(atomic.Bool)))
	defer cdpServer.Close()
	cdpURL, err := url.Parse(cdpServer.URL)
	if err != nil {
		t.Fatal(err)
	}

	proxy := NewPlaywrightProxy(upstreamURL, cdpURL, backend, "coddy-agent")
	server := httptest.NewServer(proxy)
	defer server.Close()

	// The httptest upstream binds a loopback address, so the proxy must
	// present the normalized "localhost" host the pinned upstream
	// allow-lists rather than echoing the external listener's host.
	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}`,
		nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d", resp.StatusCode)
	}
	resp.Body.Close()

	upstream.mu.Lock()
	defer upstream.mu.Unlock()
	want := "localhost:" + upstreamURL.Port()
	if upstream.lastHost != want {
		t.Fatalf("upstream Host = %q, want %q", upstream.lastHost, want)
	}
}

func TestPlaywrightProxyColdStartLaunchesSharedBrowser(t *testing.T) {
	backend := &fakePlaywrightBackend{}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	backend.openFn = func(target string) ([]byte, error) {
		cdpReady.Store(true)
		return []byte(`{"ok":true}`), nil
	}
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":11,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}`,
		nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d", resp.StatusCode)
	}
	resp.Body.Close()

	opens := backend.opens()
	if len(opens) != 1 || opens[0] != playwrightStartPage {
		t.Fatalf("OpenURL calls = %v", opens)
	}
	if upstream.requests() != 1 {
		t.Fatalf("upstream saw %d requests, want 1", upstream.requests())
	}
}

func TestPlaywrightProxyColdStartRechecksLeaseBeforeLaunch(t *testing.T) {
	// The lease reads as free for the admission check, then flips to human
	// before the launch re-check inside the cold-start path.
	var leaseCalls atomic.Int32
	backend := &fakePlaywrightBackend{leaseFn: func() (relay.LeaseState, error) {
		if leaseCalls.Add(1) >= 2 {
			return relay.LeaseState{Owner: "human", OwnerID: "session-1"}, nil
		}
		return relay.LeaseState{Owner: "none"}, nil
	}}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":12,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}`,
		nil)
	body := readRPCError(t, resp)
	if body.Error == nil || !strings.Contains(body.Error.Message, "human currently controls") {
		t.Fatalf("error = %+v", body.Error)
	}
	if opens := backend.opens(); len(opens) != 0 {
		t.Fatalf("OpenURL called %v after lease flipped", opens)
	}
	if upstream.requests() != 0 {
		t.Fatalf("upstream contacted after lease flipped")
	}
}

func TestPlaywrightProxyRechecksLeaseAfterWarmReadiness(t *testing.T) {
	// The lease reads free at admission and the CDP probe answers right
	// away, but a human claims while the request is in flight; the
	// post-readiness check must still refuse before anything is forwarded.
	var leaseCalls atomic.Int32
	backend := &fakePlaywrightBackend{leaseFn: func() (relay.LeaseState, error) {
		if leaseCalls.Add(1) == 1 {
			return relay.LeaseState{Owner: "none"}, nil
		}
		return relay.LeaseState{Owner: "human", OwnerID: "session-1"}, nil
	}}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	cdpReady.Store(true)
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":15,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}`,
		nil)
	body := readRPCError(t, resp)
	if body.Error == nil || body.Error.Message != "A human currently controls the desktop. Retry after the human releases control." {
		t.Fatalf("error = %+v", body.Error)
	}
	if string(body.ID) != "15" {
		t.Fatalf("id = %s, want 15", body.ID)
	}
	if upstream.requests() != 0 {
		t.Fatalf("upstream contacted %d times despite post-readiness denial", upstream.requests())
	}
	if opens := backend.opens(); len(opens) != 0 {
		t.Fatalf("OpenURL called %v", opens)
	}
}

func TestPlaywrightProxyColdStartTimeoutIsClearError(t *testing.T) {
	backend := &fakePlaywrightBackend{}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool // never ready
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":13,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}`,
		nil)
	body := readRPCError(t, resp)
	if body.Error == nil || !strings.Contains(body.Error.Message, "debugging endpoint") {
		t.Fatalf("error = %+v", body.Error)
	}
	if upstream.requests() != 0 {
		t.Fatalf("upstream contacted before browser was ready")
	}
}

func TestPlaywrightProxyUpstreamFailureIs502(t *testing.T) {
	backend := &fakePlaywrightBackend{}
	upstreamServer := httptest.NewServer(http.NotFoundHandler())
	upstreamURL, _ := url.Parse(upstreamServer.URL)
	upstreamServer.Close() // nothing listening now

	cdpServer := httptest.NewServer(cdpReadyHandler(new(atomic.Bool)))
	defer cdpServer.Close()
	cdpURL, _ := url.Parse(cdpServer.URL)

	proxy := NewPlaywrightProxy(upstreamURL, cdpURL, backend, "coddy-agent")
	server := httptest.NewServer(proxy)
	defer server.Close()

	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":14,"method":"initialize","params":{}}`,
		nil)
	if resp.StatusCode != http.StatusBadGateway {
		t.Fatalf("status = %d, want 502", resp.StatusCode)
	}
	resp.Body.Close()
}

func TestPlaywrightProxyStreamsSSEEvents(t *testing.T) {
	backend := &fakePlaywrightBackend{}
	release := make(chan struct{})
	upstreamDone := make(chan struct{})
	upstream := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer close(upstreamDone)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = fmt.Fprint(w, "event: message\ndata: {\"jsonrpc\":\"2.0\"}\n\n")
		w.(http.Flusher).Flush()
		<-release
	})
	var cdpReady atomic.Bool
	_, server := newPlaywrightTestProxy(t, backend, upstream, cdpReadyHandler(&cdpReady))

	req, _ := http.NewRequest(http.MethodGet, server.URL+"/playwright/mcp", nil)
	req.Header.Set("Accept", "text/event-stream")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d", resp.StatusCode)
	}

	// The first SSE event must arrive while the upstream handler is still
	// blocked — proving the proxy streams instead of buffering.
	lineCh := make(chan string, 1)
	go func() {
		reader := bufio.NewReader(resp.Body)
		line, _ := reader.ReadString('\n')
		lineCh <- line
	}()
	select {
	case line := <-lineCh:
		if !strings.Contains(line, "event: message") {
			t.Fatalf("first SSE line = %q", line)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("SSE event was not flushed before upstream completion")
	}

	select {
	case <-upstreamDone:
		t.Fatal("upstream handler returned before the client disconnected")
	default:
	}
	close(release)
	select {
	case <-upstreamDone:
	case <-time.After(3 * time.Second):
		t.Fatal("upstream handler did not finish after release")
	}
}

func TestPlaywrightProxyRequiresBearerOnExternalRoute(t *testing.T) {
	backend := &fakePlaywrightBackend{}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	proxy, _ := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	// The external listener wraps the same proxy in BearerAuth; verify the
	// composition rejects missing and wrong tokens before any proxy logic.
	handler := BearerAuth(proxy, "test-token-0123456789")
	for _, header := range []string{"", "Bearer wrong", "test-token-0123456789"} {
		req := httptest.NewRequest(http.MethodPost, "/playwright/mcp",
			strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"ping"}`))
		if header != "" {
			req.Header.Set("Authorization", header)
		}
		recorder := httptest.NewRecorder()
		handler.ServeHTTP(recorder, req)
		if header == "Bearer test-token-0123456789" {
			if recorder.Code == http.StatusUnauthorized {
				t.Fatal("valid token rejected")
			}
			continue
		}
		if recorder.Code != http.StatusUnauthorized {
			t.Fatalf("Authorization %q returned %d, want 401", header, recorder.Code)
		}
	}
}

func waitForActivityNotes(t *testing.T, backend *fakePlaywrightBackend, want int) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if backend.notes() >= want {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("activity notes = %d, want %d", backend.notes(), want)
}

func TestPlaywrightProxyNotesActivityAroundAdmittedToolCall(t *testing.T) {
	backend := &fakePlaywrightBackend{}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	cdpReady.Store(true)
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}`,
		nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d", resp.StatusCode)
	}
	var result struct {
		Result json.RawMessage `json:"result"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if upstream.requests() != 1 {
		t.Fatalf("upstream saw %d requests, want 1", upstream.requests())
	}
	waitForActivityNotes(t, backend, 2)
}

func TestPlaywrightProxySkipsActivityNotesForDeniedCallAndList(t *testing.T) {
	backend := &fakePlaywrightBackend{leaseFn: func() (relay.LeaseState, error) {
		return relay.LeaseState{Owner: "human", OwnerID: "session-1"}, nil
	}}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	cdpReady.Store(true)
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}`,
		nil)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("denied status = %d", resp.StatusCode)
	}

	resp = postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":9,"method":"tools/list"}`,
		nil)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("tools/list status = %d", resp.StatusCode)
	}

	if got := backend.notes(); got != 0 {
		t.Fatalf("activity notes = %d, want 0 for denied call and tools/list", got)
	}
}

func TestPlaywrightProxyActivityNoteFailureKeepsResponse(t *testing.T) {
	backend := &fakePlaywrightBackend{noteFn: func() error {
		return fmt.Errorf("desktop unreachable")
	}}
	upstream := &rpcUpstream{}
	var cdpReady atomic.Bool
	cdpReady.Store(true)
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&cdpReady))

	resp := postJSON(t, server.URL+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":10,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}`,
		nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200 despite note failure", resp.StatusCode)
	}
	var result struct {
		Result json.RawMessage `json:"result"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	waitForActivityNotes(t, backend, 2)
}
