package mcpserver

import (
	"encoding/json"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

// callBrowser runs one tool call and returns the error message, or "".
func callBrowser(t *testing.T, address, tool string) string {
	t.Helper()
	response := postJSON(t, address+"/playwright/mcp",
		`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"`+tool+`","arguments":{}}}`, nil)
	defer response.Body.Close()
	var answer jsonRPCErrorBody
	if err := json.NewDecoder(response.Body).Decode(&answer); err != nil {
		t.Fatal(err)
	}
	if string(answer.ID) != "3" {
		t.Fatalf("id = %s", answer.ID)
	}
	if answer.Error == nil {
		return ""
	}
	return answer.Error.Message
}

func TestBrowserResultIsWithheldAfterATakeover(t *testing.T) {
	for name, after := range map[string]virdes.LeaseState{
		"person still has control": {Owner: "human", Takeovers: 1},
		"person already released":  {Owner: "none", Takeovers: 1},
	} {
		t.Run(name, func(t *testing.T) {
			var now atomic.Value
			now.Store(virdes.LeaseState{Owner: "none"})
			backend := &fakePlaywrightBackend{leaseFn: func() (virdes.LeaseState, error) {
				return now.Load().(virdes.LeaseState), nil
			}}
			upstream := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				now.Store(after)
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = w.Write([]byte("event: message\ndata: {\"result\":\"hunter2\"}\n\n"))
			})
			var ready atomic.Bool
			ready.Store(true)
			_, server := newPlaywrightTestProxy(t, backend, upstream, cdpReadyHandler(&ready))
			message := callBrowser(t, server.URL, "browser_wait_for")
			if message == "" || strings.Contains(message, "hunter2") {
				t.Fatalf("message = %q", message)
			}
		})
	}
}

func TestBrowserLogsStayPrivateUntilAPageIsLoaded(t *testing.T) {
	var takeovers atomic.Int64
	backend := &fakePlaywrightBackend{leaseFn: func() (virdes.LeaseState, error) {
		return virdes.LeaseState{Owner: "none", Takeovers: int(takeovers.Load())}, nil
	}}
	upstream := &rpcUpstream{}
	var ready atomic.Bool
	ready.Store(true)
	_, server := newPlaywrightTestProxy(t, backend, upstream.handler(), cdpReadyHandler(&ready))

	step := func(tool string, refused bool) {
		t.Helper()
		if message := callBrowser(t, server.URL, tool); (message != "") != refused {
			t.Fatalf("%s: message = %q, want refused = %v", tool, message, refused)
		}
	}
	step("browser_network_requests", false)
	step("browser_tabs", false)
	step("browser_console_messages", false)
	takeovers.Store(1)
	step("browser_snapshot", false)
	step("browser_network_requests", true)
	step("browser_network_request", true)
	step("browser_console_messages", true)
	step("browser_navigate", false)
	step("browser_network_requests", false)
	step("browser_tabs", false)
	step("browser_network_requests", true)
	step("browser_start_tracing", true)
	step("browser_start_video", true)
}
