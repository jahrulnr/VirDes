package virdes

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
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
			if body["agentId"] != "test-agent" {
				t.Fatalf("agentId = %#v", body["agentId"])
			}
			w.WriteHeader(http.StatusNoContent)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"owner":"agent","ownerId":"test-agent"}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	err = client.Apply(context.Background(), "test-agent", []Action{{Type: "click", Button: "left"}})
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
		_, _ = w.Write([]byte(`{"owner":"agent","ownerId":"test-agent"}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	if err := client.Heartbeat(context.Background(), "test-agent"); err != nil {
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
	err = client.Claim(context.Background(), "test-agent")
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

func TestClientStopRecordingBodies(t *testing.T) {
	cases := []struct {
		name       string
		discard    bool
		keepPauses bool
		wantPath   string
		wantBody   string
	}{
		{name: "save keeps pauses", discard: false, keepPauses: true, wantPath: "/api/v1/recording/stop", wantBody: `{"keepPauses":true}`},
		{name: "save drops pauses", discard: false, keepPauses: false, wantPath: "/api/v1/recording/stop", wantBody: `{}`},
		{name: "discard ignores pauses", discard: true, keepPauses: true, wantPath: "/api/v1/recording/discard", wantBody: `{}`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != tc.wantPath {
					t.Fatalf("path = %q, want %q", r.URL.Path, tc.wantPath)
				}
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Fatal(err)
				}
				encoded, _ := json.Marshal(body)
				if string(encoded) != tc.wantBody {
					t.Fatalf("body = %s, want %s", encoded, tc.wantBody)
				}
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"status":"saved"}`))
			}))
			defer server.Close()

			client, err := NewClient(server.URL, "operator-secret", server.Client())
			if err != nil {
				t.Fatal(err)
			}
			if _, err := client.StopRecording(context.Background(), tc.discard, tc.keepPauses); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestClientRenderRecordingBodies(t *testing.T) {
	cases := []struct {
		name       string
		recName    string
		keepPauses bool
		wantBody   string
	}{
		{name: "with name and pauses", recName: "virdes-20261224-120000.mp4", keepPauses: true, wantBody: `{"keepPauses":true,"name":"virdes-20261224-120000.mp4"}`},
		{name: "without name", recName: "", keepPauses: false, wantBody: `{}`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/api/v1/recording/render" {
					t.Fatalf("path = %q", r.URL.Path)
				}
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Fatal(err)
				}
				encoded, _ := json.Marshal(body)
				if string(encoded) != tc.wantBody {
					t.Fatalf("body = %s, want %s", encoded, tc.wantBody)
				}
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"status":"rendering"}`))
			}))
			defer server.Close()

			client, err := NewClient(server.URL, "operator-secret", server.Client())
			if err != nil {
				t.Fatal(err)
			}
			if _, err := client.RenderRecording(context.Background(), tc.recName, tc.keepPauses); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestClientReviewRecordingReturnsImageBytes(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if r.Method != http.MethodPost || r.URL.Path != "/api/v1/recording/review" ||
			strings.TrimSpace(string(body)) != `{"name":"virdes-20261224-120000.mp4"}` {
			t.Errorf("request = %s %s %s", r.Method, r.URL.Path, body)
		}
		_, _ = w.Write([]byte("\xff\xd8jpeg"))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	image, err := client.ReviewRecording(context.Background(), "virdes-20261224-120000.mp4")
	if err != nil || string(image) != "\xff\xd8jpeg" {
		t.Fatalf("image = %q, err = %v", image, err)
	}
}

func TestClientNoteActivityPostsEmptyBody(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/recording/activity" {
			t.Fatalf("path = %q", r.URL.Path)
		}
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if len(body) != 0 {
			t.Fatalf("body = %#v, want empty object", body)
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	if err := client.NoteActivity(context.Background()); err != nil {
		t.Fatal(err)
	}
}

func TestClientObserveUIPostsWindowFilter(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/ui/observe" || r.Method != http.MethodPost {
			t.Fatalf("request = %s %s", r.Method, r.URL.Path)
		}
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if body["window"] != "mousepad" {
			t.Fatalf("window = %#v", body["window"])
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"snapshot":412,"windows":[],"truncated":false}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	data, err := client.ObserveUI(context.Background(), "mousepad")
	if err != nil {
		t.Fatal(err)
	}
	if !json.Valid(data) || !strings.Contains(string(data), `"snapshot":412`) {
		t.Fatalf("data = %s", data)
	}
}

func TestClientResolveUIParsesElement(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/ui/resolve" {
			t.Fatalf("path = %q", r.URL.Path)
		}
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if body["ref"] != "s412e7" {
			t.Fatalf("ref = %#v", body["ref"])
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ref":"s412e7","role":"entry","name":"Name","x":100,"y":200,"bounds":{"x":1,"y":2,"width":3,"height":4},"moved":true}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	element, err := client.ResolveUI(context.Background(), "s412e7")
	if err != nil {
		t.Fatal(err)
	}
	if element.Ref != "s412e7" || element.Role != "entry" || element.Name != "Name" || element.X != 100 || element.Y != 200 || !element.Moved {
		t.Fatalf("element = %+v", element)
	}
}

func TestClientResolveUIMaps410ToBareMessage(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusGone)
		_, _ = w.Write([]byte(`{"error":{"code":"OBSERVE_AGAIN","message":"push button \"Save\" is no longer there. Call ui_inspect again."}}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	_, err = client.ResolveUI(context.Background(), "s412e1")
	if err == nil {
		t.Fatal("expected an error")
	}
	want := `push button "Save" is no longer there. Call ui_inspect again.`
	if err.Error() != want {
		t.Fatalf("error = %q, want the bare desktop message %q", err.Error(), want)
	}
	var apiErr *APIError
	if errors.As(err, &apiErr) {
		t.Fatalf("410 must not surface as *APIError: %+v", apiErr)
	}
}

func TestClientResolveUIKeepsOtherAPIErrors(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnprocessableEntity)
		_, _ = w.Write([]byte(`{"error":{"code":"VALIDATION_ERROR","message":"ref must match s<snapshot>e<index>"}}`))
	}))
	defer server.Close()

	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	_, err = client.ResolveUI(context.Background(), "bogus")
	apiErr, ok := err.(*APIError)
	if !ok || apiErr.Status != http.StatusUnprocessableEntity {
		t.Fatalf("error = %T %+v, want *APIError 422", err, err)
	}
}

func TestMoveKeepsZeroCoordinates(t *testing.T) {
	for want, action := range map[string]Action{
		`{"type":"move","x":0,"y":0}`:                {Type: "move"},
		`{"type":"move","x":0,"y":7}`:                {Type: "move", Y: 7},
		`{"type":"click","button":"left","count":1}`: {Type: "click", Button: "left", Count: 1},
	} {
		got, err := json.Marshal([]Action{action})
		if err != nil {
			t.Fatal(err)
		}
		if string(got) != "["+want+"]" {
			t.Errorf("got %s, want %s", got, want)
		}
	}
}

func TestClientContinueNeverClaims(t *testing.T) {
	var paths []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		w.WriteHeader(http.StatusNoContent)
	}))
	defer server.Close()
	client, err := NewClient(server.URL, "test-operator-token", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	if err := client.Continue(context.Background(), "agent", []Action{{Type: "move"}}); err != nil {
		t.Fatal(err)
	}
	if len(paths) != 1 || paths[0] != "/api/v1/input" {
		t.Fatalf("requests = %v", paths)
	}
}

func TestClientReadsThePaceAndRejectsAnIncompleteOne(t *testing.T) {
	body := `{"profile":"dev","pace":{"characterMs":6,"textMaxMs":60000,"textChunk":200,"settleMs":50,"moveSteps":4,"moveDelayMs":8}}`
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/profile" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(body))
	}))
	defer server.Close()
	client, err := NewClient(server.URL, "operator-secret", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	pace, err := client.Pace(context.Background())
	if err != nil || pace.TextChunk != 200 || pace.SettleMS != 50 {
		t.Fatalf("pace = %+v, err = %v", pace, err)
	}
	body = `{"profile":"dev","pace":{"characterMs":6}}`
	if _, err := client.Pace(context.Background()); err == nil {
		t.Fatal("a pace without a chunk size must be an error")
	}
}
