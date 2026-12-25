package mcpserver

import (
	"log"
	"net/http"
	"net/http/httputil"
	"net/url"
	"regexp"
	"time"
)

// evidenceDownloadLimit replaces the listener's two-minute write timeout for
// one file: a long recording over a slow link needs more than that.
const evidenceDownloadLimit = time.Hour

// evidenceName admits one plain file name. The leading dot is the raw capture
// that RECOVERY reports. The control API applies the exact pattern per kind.
var evidenceName = regexp.MustCompile(`^\.?[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)

// NewEvidenceProxy serves the listing of recordings and screenshots and the
// files themselves on the MCP listener. It swaps the caller's MCP token for
// the operator token, so the caller never needs that broader one, and it
// streams: nothing is held in memory. Mount it behind BearerAuth.
func NewEvidenceProxy(baseURL, operatorToken string) (http.Handler, error) {
	upstream, err := url.Parse(baseURL)
	if err != nil {
		return nil, err
	}
	proxy := &httputil.ReverseProxy{
		Rewrite: func(r *httputil.ProxyRequest) {
			target := *upstream
			target.Path = r.In.URL.Path
			r.Out.URL = &target
			r.Out.Host = target.Host
			// Only what a download needs goes on; above all not the MCP token.
			header := http.Header{"Authorization": {"Bearer " + operatorToken}}
			if wanted := r.In.Header.Get("Range"); wanted != "" {
				header.Set("Range", wanted)
			}
			r.Out.Header = header
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			log.Printf("evidence %s: %v", r.URL.Path, err)
			evidenceError(w, http.StatusBadGateway, "DESKTOP_UNAVAILABLE", "the desktop did not answer; try again")
		},
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if name := r.PathValue("name"); name != "" && !evidenceName.MatchString(name) {
			evidenceError(w, http.StatusNotFound, "NOT_FOUND", "no saved file with this name")
			return
		}
		_ = http.NewResponseController(w).SetWriteDeadline(time.Now().Add(evidenceDownloadLimit))
		proxy.ServeHTTP(w, r)
	}), nil
}

func evidenceError(w http.ResponseWriter, status int, code, message string) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_, _ = w.Write([]byte(`{"error":{"code":"` + code + `","message":"` + message + `"}}`))
}
