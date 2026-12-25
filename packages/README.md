# VirDes

A virtual desktop where AI agents work and humans can take over anytime.

`virdes` is an MCP server for your computer. It gives each agent session a Linux desktop
of its own in Docker, with a browser, a terminal, and a screen that you can watch. You
take over with one click, and the agent waits.

You need Docker: Docker Engine, Docker Desktop, or Docker in WSL.

## Set it up

Check Docker and download the desktop image, about 3 GB on disk:

```bash
npx -y virdes@{version} setup    # with Node.js
uvx virdes@{version} setup       # or with uv
```

Then add it to your agent application as an MCP server:

```json
{ "mcpServers": { "virdes": { "command": "npx", "args": ["-y", "virdes@{version}"] } } }
```

With uv, use the command `uvx` and the argument `virdes@{version}`. On Windows, an
application that cannot start `npx` needs the command `cmd` and the arguments
`/c npx -y virdes@{version}`.

Ask the agent, for example: "In the VirDes desktop, open example.com, take a screenshot,
and show me the desktop."

A desktop stops by itself after 15 minutes without use and keeps its files.

[All settings and commands](https://github.com/jahrulnr/virdes/blob/main/docs/LAUNCHER.md) ·
[Source code](https://github.com/jahrulnr/virdes) · MIT licence
