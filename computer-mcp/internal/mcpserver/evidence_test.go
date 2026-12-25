package mcpserver

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

const (
	evidenceMCPToken      = "mcp-token-0123456789"
	evidenceOperatorToken = "operator-token-0123456789"
)

// evidenceListener mounts the proxy the way the MCP listener does.
func evidenceListener(t *testing.T, desktop http.HandlerFunc) *httptest.Server {
	t.Helper()
	upstream := httptest.NewServer(desktop)
	t.Cleanup(upstream.Close)
	proxy, err := NewEvidenceProxy(upstream.URL, evidenceOperatorToken)
	if err != nil {
		t.Fatal(err)
	}
	mux := http.NewServeMux()
	for _, path := range []string{"/api/v1/evidence", "/api/v1/recordings/{name}"} {
		mux.Handle("GET "+path, BearerAuth(proxy, evidenceMCPToken))
	}
	server := httptest.NewUnstartedServer(mux)
	server.Config.WriteTimeout = 300 * time.Millisecond
	server.Start()
	t.Cleanup(server.Close)
	return server
}

func getEvidence(t *testing.T, address string, header map[string]string) (*http.Response, string) {
	t.Helper()
	request, err := http.NewRequest(http.MethodGet, address, nil)
	if err != nil {
		t.Fatal(err)
	}
	request.Header.Set("Authorization", "Bearer "+evidenceMCPToken)
	for name, value := range header {
		request.Header.Set(name, value)
	}
	response, err := http.DefaultClient.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	body, err := io.ReadAll(response.Body)
	if err != nil {
		t.Fatalf("read body: %v", err)
	}
	return response, string(body)
}

func TestEvidenceProxySwapsTheTokenAndPassesTheRange(t *testing.T) {
	var seen *http.Request
	listener := evidenceListener(t, func(w http.ResponseWriter, r *http.Request) {
		seen = r
		w.Header().Set("Content-Range", "bytes 2-4/9")
		w.WriteHeader(http.StatusPartialContent)
		_, _ = io.WriteString(w, "cde")
	})

	response, body := getEvidence(t, listener.URL+"/api/v1/recordings/virdes-20261225-090000.mp4?x=1",
		map[string]string{"Range": "bytes=2-4", "Cookie": "secret=1"})

	if response.StatusCode != http.StatusPartialContent || body != "cde" ||
		response.Header.Get("Content-Range") != "bytes 2-4/9" {
		t.Fatalf("got %d %q %v", response.StatusCode, body, response.Header)
	}
	if seen.URL.String() != "/api/v1/recordings/virdes-20261225-090000.mp4" {
		t.Errorf("desktop path = %s", seen.URL)
	}
	if got := seen.Header.Get("Authorization"); got != "Bearer "+evidenceOperatorToken {
		t.Errorf("desktop authorization = %q", got)
	}
	if seen.Header.Get("Range") != "bytes=2-4" || seen.Header.Get("Cookie") != "" {
		t.Errorf("desktop headers = %v", seen.Header)
	}
	for name, values := range response.Header {
		if strings.Contains(strings.Join(values, " "), evidenceOperatorToken) {
			t.Errorf("header %s holds the operator token", name)
		}
	}
}

func TestEvidenceProxyRejectsNamesThatAreNotOneFile(t *testing.T) {
	listener := evidenceListener(t, func(_ http.ResponseWriter, r *http.Request) {
		t.Errorf("request reached the desktop: %s", r.URL)
	})
	for _, name := range []string{"..%2Fhealth", "%2e%2e", "..", "a%2Fb.mp4", "a%00.mp4", "%20", "a%0d%0a.mp4", strings.Repeat("a", 200)} {
		response, _ := getEvidence(t, listener.URL+"/api/v1/recordings/"+name, nil)
		if response.StatusCode != http.StatusNotFound {
			t.Errorf("%q: got %d, want 404", name, response.StatusCode)
		}
	}
}

func TestEvidenceProxyOutlivesTheListenerWriteTimeout(t *testing.T) {
	listener := evidenceListener(t, func(w http.ResponseWriter, _ *http.Request) {
		for range 5 {
			_, _ = io.WriteString(w, "part ")
			_ = http.NewResponseController(w).Flush()
			time.Sleep(120 * time.Millisecond)
		}
	})
	if _, body := getEvidence(t, listener.URL+"/api/v1/recordings/virdes-20261225-090000.mp4", nil); body != strings.Repeat("part ", 5) {
		t.Fatalf("download was cut: %q", body)
	}
}

func TestEvidenceProxyPassesDesktopErrorsAndHidesConnectionDetails(t *testing.T) {
	listener := evidenceListener(t, func(w http.ResponseWriter, _ *http.Request) {
		http.Error(w, `{"error":{"code":"NOT_FOUND"}}`, http.StatusNotFound)
	})
	if response, body := getEvidence(t, listener.URL+"/api/v1/recordings/virdes-20261225-090000.mp4", nil); response.StatusCode != 404 || !strings.Contains(body, "NOT_FOUND") {
		t.Fatalf("got %d %q", response.StatusCode, body)
	}

	proxy, err := NewEvidenceProxy("http://127.0.0.1:9", evidenceOperatorToken)
	if err != nil {
		t.Fatal(err)
	}
	recorder := httptest.NewRecorder()
	proxy.ServeHTTP(recorder, httptest.NewRequest(http.MethodGet, "/api/v1/evidence", nil))
	if recorder.Code != http.StatusBadGateway || strings.Contains(recorder.Body.String(), "127.0.0.1") {
		t.Fatalf("got %d %q", recorder.Code, recorder.Body.String())
	}
}
