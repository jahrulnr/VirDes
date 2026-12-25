#!/usr/bin/env node
"use strict";
// Starts the virdes program built for this platform. Everything it prints
// belongs to the child: stdout is the MCP channel, so this file never writes
// there.
const { spawn } = require("node:child_process");
const path = require("node:path");
const os = require("node:os");

const PLATFORMS = { linux: "linux", darwin: "darwin", win32: "windows" };
const ARCHES = { x64: "amd64", arm64: "arm64" };

const platform = PLATFORMS[process.platform];
const arch = ARCHES[process.arch];
if (!platform || !arch) {
  console.error(
    `virdes: no program for ${process.platform}/${process.arch}`
  );
  process.exit(1);
}

const program = path.join(
  __dirname,
  `virdes-${platform}-${arch}${process.platform === "win32" ? ".exe" : ""}`
);
const child = spawn(program, process.argv.slice(2), {
  stdio: "inherit",
  windowsHide: true,
});

const SIGNAL_NUMBERS = {
  SIGHUP: 1,
  SIGINT: 2,
  SIGTERM: 15,
};
for (const name of Object.keys(SIGNAL_NUMBERS)) {
  process.on(name, () => {
    try {
      child.kill(name);
    } catch {
      // The child is already gone.
    }
  });
}

child.on("error", (error) => {
  console.error(`virdes: could not start ${program}: ${error.message}`);
  process.exit(1);
});

child.on("exit", (code, signal) => {
  if (signal) {
    const number = SIGNAL_NUMBERS[signal];
    process.exit(number === undefined ? 1 : 128 + number);
  }
  process.exit(code === null ? 1 : code);
});
