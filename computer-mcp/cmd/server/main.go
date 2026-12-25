package main

import (
	"log"
	"net/http"
	"net/url"
	"os"
	"time"

	"github.com/jahrulnr/virdes/computer-mcp/internal/computer"
	"github.com/jahrulnr/virdes/computer-mcp/internal/mcpserver"
	"github.com/jahrulnr/virdes/computer-mcp/internal/virdes"
)

func healthz(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write([]byte(`{"status":"ok"}`))
}

// healthMux is the token-free loopback listener. It answers health checks
// only; MCP, Playwright, and evidence downloads live on the bearer-token
// listener built by mcpMux.
func healthMux() *http.ServeMux {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", healthz)
	return mux
}

// mcpMux builds the bearer-token listener: the only place MCP, the Playwright
// admission proxy, and the saved recordings and screenshots are served.
func mcpMux(service *computer.Service, browser, evidence http.Handler, token string) *http.ServeMux {
	mux := http.NewServeMux()
	mux.Handle("GET /healthz", mcpserver.BearerAuth(http.HandlerFunc(healthz), token))
	mux.Handle("/mcp", mcpserver.NewExternalHTTPHandler(service, token))
	mux.Handle("/playwright/mcp", mcpserver.BearerAuth(browser, token))
	for _, path := range []string{"/api/v1/evidence", "/api/v1/recordings/{name}", "/api/v1/screenshots/{name}"} {
		mux.Handle("GET "+path, mcpserver.BearerAuth(evidence, token))
	}
	return mux
}

func server(addr string, handler http.Handler) *http.Server {
	return &http.Server{
		Addr:              addr,
		Handler:           handler,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       30 * time.Second,
		WriteTimeout:      2 * time.Minute,
		IdleTimeout:       2 * time.Minute,
	}
}

func main() {
	baseURL := envOr("VIRDES_BASE_URL", "http://127.0.0.1:8080")
	operatorToken := os.Getenv("VIRDES_OPERATOR_TOKEN")
	client, err := virdes.NewClient(baseURL, operatorToken, &http.Client{Timeout: 45 * time.Second})
	if err != nil {
		log.Fatal(err)
	}
	agentID := envOr("VIRDES_AGENT_ID", "mcp-agent")
	service := computer.NewService(client, agentID)

	// The Playwright proxy admits Streamable HTTP traffic for the pinned
	// upstream and enforces the desktop control lease on browser operations.
	// The upstream owns sessions; the proxy only gates admission and
	// cold-starts the shared Chromium through the desktop launcher.
	browser := mcpserver.NewPlaywrightProxy(
		&url.URL{Scheme: "http", Host: "127.0.0.1:8931"},
		&url.URL{Scheme: "http", Host: "127.0.0.1:9222"},
		client,
		agentID,
	)

	healthServer := server(envOr("LISTEN_ADDR", "127.0.0.1:8090"), healthMux())
	log.Printf("virdes computer MCP health listener on %s", healthServer.Addr)

	// The bearer-token listener is the only MCP surface. It is how external
	// agents reach the desktop; without it the container serves health only.
	if external := os.Getenv("VIRDES_MCP_EXTERNAL_LISTEN"); external != "" {
		token := os.Getenv("VIRDES_MCP_TOKEN")
		if len(token) < 16 {
			log.Fatal("VIRDES_MCP_EXTERNAL_LISTEN requires VIRDES_MCP_TOKEN of at least 16 characters")
		}
		evidence, err := mcpserver.NewEvidenceProxy(baseURL, operatorToken)
		if err != nil {
			log.Fatal(err)
		}
		externalServer := server(external, mcpMux(service, browser, evidence, token))
		log.Printf("virdes computer MCP listener on %s (bearer token required)", externalServer.Addr)
		go func() {
			if err := externalServer.ListenAndServe(); err != nil && err != http.ErrServerClosed {
				log.Fatal(err)
			}
		}()
	}

	if err := healthServer.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		log.Fatal(err)
	}
}

func envOr(name, fallback string) string {
	if value := os.Getenv(name); value != "" {
		return value
	}
	return fallback
}
