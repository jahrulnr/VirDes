package mcpserver

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"strconv"
	"sync"
)

// While a person has control the browser is private: no call is admitted, a
// result that arrives late is withheld, and what the browser logged about that
// time stays unreadable afterwards.

const (
	humanHasBrowser = "A human currently controls the desktop. The browser is private until they finish; wait with computer wait_for_idle, then look again."
	// maxBrowserResult bounds a tool result, which is held until the lease is checked.
	maxBrowserResult = 64 << 20
)

type browserCallKey struct{}

// browserCall is an admitted browser tool call on its way to the upstream.
type browserCall struct {
	id        json.RawMessage
	takeovers int
}

func toolName(message map[string]json.RawMessage) string {
	var params struct {
		Name string `json:"name"`
	}
	_ = json.Unmarshal(message["params"], &params)
	return params.Name
}

// withholdPrivateResult replaces the result of a browser call when a person
// took control while it ran: a wait or a screenshot may show what they did.
func (p *playwrightProxy) withholdPrivateResult(response *http.Response) error {
	call, ok := response.Request.Context().Value(browserCallKey{}).(browserCall)
	if !ok {
		return nil
	}
	body, err := io.ReadAll(io.LimitReader(response.Body, maxBrowserResult+1))
	_ = response.Body.Close()
	if err != nil {
		return err
	}
	message := ""
	if len(body) > maxBrowserResult {
		message = "the browser result is larger than 64 MiB"
	} else if state, denial := p.lease(response.Request.Context()); denial != nil {
		message = denial.message
	} else if state.Takeovers != call.takeovers {
		message = "A person used the desktop while this ran, so its result is withheld. Look again."
	}
	if message != "" {
		body, err = json.Marshal(jsonRPCErrorBody{JSONRPC: "2.0", ID: call.id, Error: &jsonRPCError{Code: jsonRPCServerError, Message: message}})
		if err != nil {
			return err
		}
		response.StatusCode = http.StatusOK
		response.Header.Set("Content-Type", "application/json")
	}
	response.Body = io.NopCloser(bytes.NewReader(body))
	response.ContentLength = int64(len(body))
	response.TransferEncoding = nil
	response.Header.Set("Content-Length", strconv.Itoa(len(body)))
	return nil
}

// privateLogs keeps the browser's own logs of a takeover from the agent. The
// upstream lists the requests, with their bodies, and the console messages
// since the page was loaded, so a login the person did is still in there.
// Loading a page clears them. Traces and videos would run on through a
// takeover, and nothing can cut that part out.
type privateLogs struct {
	mu        sync.Mutex
	takeovers int
	private   bool
}

func (l *privateLogs) admit(tool string, takeovers int) *playwrightDenial {
	l.mu.Lock()
	defer l.mu.Unlock()
	if takeovers != l.takeovers {
		l.takeovers = takeovers
		l.private = true
	}
	switch tool {
	case "browser_navigate":
		l.private = false
	case "browser_tabs":
		// Another tab has its own log.
		l.private = takeovers > 0
	case "browser_network_requests", "browser_network_request", "browser_console_messages":
		if l.private {
			return &playwrightDenial{message: "A person used the browser, so its network and console logs are private. Load a page with browser_navigate; the logs start again there."}
		}
	case "browser_start_tracing", "browser_start_video":
		return &playwrightDenial{message: "Not available: it would also capture what a person does after taking control. Use record_screen for a video; it pauses for them."}
	}
	return nil
}
