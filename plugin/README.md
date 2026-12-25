# VirDes desktop plugin

Gives an agent the tools and the working rules for a running
[VirDes](https://github.com/jahrulnr/virdes) desktop:

- `desktop` MCP server: screen, pointer, keyboard, terminal, storage, recording
- `browser` MCP server: DOM, console, and network of the desktop's visible browser
- `virtual-desktop` skill: how to work there without leaving copies and caches behind
- `app-demo` skill: how to plan, record, and check a demo video of an app

Start the desktop first; the plugin does not start Docker. To give each agent a desktop of
its own that starts by itself, use the [launcher](../docs/LAUNCHER.md#set-it-up) instead,
with `npx`, `uvx`, or as a plain program.

## Install

**NusaShell:** Settings → Plugins → Add marketplace, enter this repository's Git
URL or folder, and install `virdes`. Or from a terminal:

```bash
nusashell plugin marketplace add https://github.com/jahrulnr/virdes
nusashell plugin install https://github.com/jahrulnr/virdes --path plugin
```

**Claude Code**

```bash
claude plugin marketplace add jahrulnr/virdes
claude plugin install virdes@virdes
```

**Codex** has no plugin settings, so it always uses port 8091 on this computer and
reads the token from the environment:

```bash
codex plugin marketplace add jahrulnr/virdes
codex plugin add virdes@virdes
export MCP_AUTH_TOKEN='the value in your .env'
```

## Settings

| Setting | Value |
| --- | --- |
| Desktop address | `http://127.0.0.1:8091` unless you changed the port |
| MCP token | `MCP_AUTH_TOKEN` from the desktop's `.env` |
