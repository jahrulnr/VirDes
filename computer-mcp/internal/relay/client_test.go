package relay

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestClientClaimsBeforeSendingInput(t *testing.T) {
	t.Helper()
	var paths []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		if got := r.Header.Get("Authorization"); got != "Bearer operator-secret" {
			t.Fatalf("Authorization = %q", got)
		}
		if r.URL.Path == "/api/v1/input" {
			var body map[string]any
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Fatal(err)
			}
			if body["agentId"] != "coddy-1" {
				t.Fatalf("agentId = %#v", body["agentId"])
			}
			w.WriteHeader(http.StatusNoContent)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"owner":"agent","ownerId":"coddy-1"}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	err = client.Apply(context.Background(), "coddy-1", []Action{{Type: "click", Button: "left"}})
	if err != nil {
		t.Fatal(err)
	}

	want := []string{"/api/v1/control/agent/claim", "/api/v1/input"}
	if len(paths) != len(want) || paths[0] != want[0] || paths[1] != want[1] {
		t.Fatalf("paths = %v, want %v", paths, want)
	}
}

func TestClientHeartbeatsAgentLease(t *testing.T) {
	var paths []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"owner":"agent","ownerId":"coddy-1"}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	if err := client.Heartbeat(context.Background(), "coddy-1"); err != nil {
		t.Fatal(err)
	}
	if len(paths) != 1 || paths[0] != "/api/v1/control/agent/heartbeat" {
		t.Fatalf("paths = %v", paths)
	}
}

func TestClientPreservesHumanControlConflict(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"error":{"code":"CONTROL_CONFLICT","message":"human currently controls the desktop"}}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	err = client.Claim(context.Background(), "coddy-1")
	apiErr, ok := err.(*APIError)
	if !ok {
		t.Fatalf("error = %T %v, want *APIError", err, err)
	}
	if apiErr.Status != http.StatusConflict || apiErr.Code != "CONTROL_CONFLICT" {
		t.Fatalf("API error = %+v", apiErr)
	}
}

func TestClientReadsScreenshotAndCursor(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/screenshot":
			w.Header().Set("Content-Type", "image/png")
			_, _ = w.Write([]byte("\x89PNG\r\n\x1a\nimage"))
		case "/api/v1/cursor":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"x":12,"y":34,"screen":0,"window":99}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	png, err := client.Screenshot(context.Background())
	if err != nil || string(png[:8]) != "\x89PNG\r\n\x1a\n" {
		t.Fatalf("screenshot = %q, err = %v", png, err)
	}
	position, err := client.Cursor(context.Background())
	if err != nil || position.X != 12 || position.Y != 34 {
		t.Fatalf("position = %+v, err = %v", position, err)
	}
}

func TestClientSaveScreenshotReturnsPersistedBytes(t *testing.T) {
	persisted := []byte("\x89PNG\r\n\x1a\nwritten-to-disk")
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/screenshot/save" {
			http.NotFound(w, r)
			return
		}
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if body["path"] != "/tmp/shot.png" {
			t.Fatalf("path = %#v", body["path"])
		}
		if body["includeImage"] != true {
			t.Fatalf("includeImage = %#v, want true so the saved bytes come back", body["includeImage"])
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"path":"/tmp/shot.png","sizeBytes":23,"location":"container","pngBase64":"` +
			base64.StdEncoding.EncodeToString(persisted) + `"}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	metadata, image, err := client.SaveScreenshot(context.Background(), "/tmp/shot.png")
	if err != nil {
		t.Fatal(err)
	}
	if string(image) != string(persisted) {
		t.Fatalf("image = %q, want the persisted bytes %q", image, persisted)
	}
	if strings.Contains(string(metadata), "pngBase64") {
		t.Fatalf("metadata = %s, want the image payload stripped", metadata)
	}
	var document map[string]any
	if err := json.Unmarshal(metadata, &document); err != nil {
		t.Fatalf("metadata = %s: %v", metadata, err)
	}
	if document["path"] != "/tmp/shot.png" || document["sizeBytes"] != float64(23) {
		t.Fatalf("metadata = %s", metadata)
	}
}

func TestClientSaveScreenshotRejectsMissingImage(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"path":"/tmp/shot.png","sizeBytes":23}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := client.SaveScreenshot(context.Background(), "/tmp/shot.png"); err == nil {
		t.Fatal("expected an error when the response omits the saved image")
	}
}

func TestClientSaveScreenshotRejectsMalformedBase64(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"path":"/tmp/shot.png","sizeBytes":23,"pngBase64":"!!!not-base64!!!"}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := client.SaveScreenshot(context.Background(), "/tmp/shot.png"); err == nil {
		t.Fatal("expected an error when pngBase64 is not valid base64")
	}
}

func TestClientSaveScreenshotRejectsNonPNGImage(t *testing.T) {
	notPNG := base64.StdEncoding.EncodeToString([]byte("GIF89a not a png"))
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"path":"/tmp/shot.png","sizeBytes":16,"pngBase64":"` + notPNG + `"}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	_, _, err = client.SaveScreenshot(context.Background(), "/tmp/shot.png")
	if err == nil || !strings.Contains(err.Error(), "invalid PNG") {
		t.Fatalf("err = %v, want invalid PNG rejection", err)
	}
}

func TestClientSaveScreenshotRejectsOversizedResponse(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"path":"/tmp/big.png","pngBase64":"` +
			strings.Repeat("A", maxResponseBytes) + `"}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	_, _, err = client.SaveScreenshot(context.Background(), "/tmp/big.png")
	if err == nil || !strings.Contains(err.Error(), "exceeds") {
		t.Fatalf("err = %v, want a response-size bound error", err)
	}
}

func TestClientSaveScreenshotSurfacesPayloadTooLarge(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusRequestEntityTooLarge)
		_, _ = w.Write([]byte(`{"error":{"code":"PAYLOAD_TOO_LARGE","message":"captured PNG does not fit the 8 MiB response envelope"}}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	_, _, err = client.SaveScreenshot(context.Background(), "/tmp/big.png")
	apiErr, ok := err.(*APIError)
	if !ok {
		t.Fatalf("error = %T %v, want *APIError", err, err)
	}
	if apiErr.Status != http.StatusRequestEntityTooLarge || apiErr.Code != "PAYLOAD_TOO_LARGE" {
		t.Fatalf("API error = %+v", apiErr)
	}
}

func TestClientOpensURL(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/apps/open" {
			http.NotFound(w, r)
			return
		}
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if body["url"] != "http://127.0.0.1:8077" {
			t.Fatalf("url = %#v", body["url"])
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"url":"http://127.0.0.1:8077","windowId":7,"focused":true}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	data, err := client.OpenURL(context.Background(), "http://127.0.0.1:8077")
	if err != nil {
		t.Fatal(err)
	}
	if !json.Valid(data) || string(data) == "" {
		t.Fatalf("data = %q", data)
	}
}
