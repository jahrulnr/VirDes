package main

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/jahrulnr/virdes/computer-mcp/internal/computer"
	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

func testService(t *testing.T) *computer.Service {
	t.Helper()
	client, err := virdes.NewClient("http://127.0.0.1:9", "test-operator-token-0123456789", &http.Client{Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	return computer.NewService(client, "test-agent")
}

func TestHealthMuxServesOnlyHealthz(t *testing.T) {
	mux := healthMux()

	for _, tc := range []struct {
		method string
		path   string
	}{
		{"GET", "/healthz"},
		{"GET", "/mcp"},
		{"POST", "/mcp"},
		{"GET", "/playwright/mcp"},
		{"POST", "/playwright/mcp"},
		{"GET", "/api/v1/screenshots/frame.png"},
		{"GET", "/api/v1/recordings/virdes-20261225-090000.mp4"},
		{"GET", "/api/v1/evidence"},
	} {
		recorder := httptest.NewRecorder()
		request := httptest.NewRequest(tc.method, tc.path, nil)
		mux.ServeHTTP(recorder, request)
		want := http.StatusNotFound
		if tc.method == "GET" && tc.path == "/healthz" {
			want = http.StatusOK
		}
		if recorder.Code != want {
			t.Errorf("%s %s: got %d, want %d", tc.method, tc.path, recorder.Code, want)
		}
	}
}

func TestMCPMuxRequiresBearerToken(t *testing.T) {
	browser := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	mux := mcpMux(testService(t), browser, browser, "secret-token-0123456789")

	for _, path := range []string{"/mcp", "/playwright/mcp", "/api/v1/screenshots/frame.png", "/api/v1/recordings/virdes-20261225-090000.mp4", "/api/v1/evidence", "/healthz"} {
		recorder := httptest.NewRecorder()
		mux.ServeHTTP(recorder, httptest.NewRequest("GET", path, nil))
		if recorder.Code != http.StatusUnauthorized {
			t.Errorf("GET %s without token: got %d, want 401", path, recorder.Code)
		}
	}

	recorder := httptest.NewRecorder()
	request := httptest.NewRequest("GET", "/healthz", nil)
	request.Header.Set("Authorization", "Bearer secret-token-0123456789")
	mux.ServeHTTP(recorder, request)
	if recorder.Code != http.StatusOK {
		t.Errorf("GET /healthz with token: got %d, want 200", recorder.Code)
	}
}
