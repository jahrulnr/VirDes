# VirDes plugin

Gives each agent a [VirDes](https://github.com/jahrulnr/virdes) desktop of its own, and the
working rules for it:

- `desktop` MCP server: the [launcher](../docs/LAUNCHER.md). It starts a desktop at the first
  tool call and passes on the tools for the screen, the terminal, recordings, and the browser
- `virtual-desktop` skill: how to work there without leaving copies and caches behind
- `app-demo` skill: how to plan, record, and check a demo video of an app

You need Docker, and Node.js 18 or later. There is no address and no token to fill in. The
first tool call downloads the desktop image, about 770 MB.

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

**Codex**

```bash
codex plugin marketplace add jahrulnr/virdes
codex plugin add virdes@virdes
```

## See the desktop

Ask the agent to show it. The page opens in your browser, signed in.

An unused desktop stops after 15 minutes and keeps its files. At most three run at the same
time. To change this, or to show your project folder in the desktop, turn the plugin off and
[add the launcher yourself](../docs/LAUNCHER.md#set-it-up) with other
[settings](../docs/LAUNCHER.md#settings).

## From version 0.1

Version 0.1 connected every agent to one desktop that you started with Compose, and asked for
its address and token. After the update, both settings are gone. To keep using that desktop,
turn the plugin off and [add its two addresses by hand](../README.md#one-desktop-with-fixed-ports).
