# ADR 0003: Ship the desktop without an agent

- Status: accepted
- Date: 2026-12-25
- Supersedes: [ADR 0001](0001-coddy-go-mcp-sidecar.md), and the Coddy parts of
  [ADR 0002](0002-single-container-community-runtime.md). The single-container layout
  stays.

## Context

ADR 0001 chose Coddy as a temporary agent until NusaShell could take that role. NusaShell,
Claude Code, and Codex now drive the desktop over MCP with the same tools. The bundled
agent had become a second product to maintain: a patched build, a chat UI, model
credentials, a gateway, stored conversations, and an MCP listener without a token.

## Decision

Remove Coddy and everything that exists only for it. VirDes provides the desktop, the
handoff between human and agent, and the MCP tools. The agent, its model, and its
conversations belong to the client.

All MCP access goes through one listener that requires a bearer token. The listener on
container loopback answers only the health check.

## Consequences

- VirDes needs an external agent to be useful. The quick start says so.
- Starting needs no model key, and the image and its build are smaller.
- Taking control no longer cancels the agent's turn. The lease stops its input at once
  with HTTP 409; the client decides what the agent does next.
- Programs inside the desktop can no longer reach the MCP tools without the token.
- The volume `coddy-state` from older installs is left alone. VirDes neither mounts nor
  deletes it; the owner may remove it.
