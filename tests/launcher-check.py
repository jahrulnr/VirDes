#!/usr/bin/env python3
"""Start a real desktop through the launcher, use it, stop it, and remove it.

Usage: tests/launcher-check.py PROGRAM
The image is virdes:local unless VIRDES_IMAGE names another one.
"""

import json
import os
import re
import subprocess
import sys
import tempfile


class Client:
    """A minimal MCP client over stdio."""

    def __init__(self, program):
        environment = {
            "VIRDES_IMAGE": "virdes:local",
            **os.environ,
            "VIRDES_SESSION": f"launcher-check-{os.getpid()}",
            "VIRDES_MAX_DESKTOPS": "100",
        }
        self.process = subprocess.Popen(
            [program], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env=environment, cwd=tempfile.gettempdir(),
        )
        self.number = 0
        self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "launcher-check", "version": "0"},
        })
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def request(self, method, parameters):
        self.number += 1
        self.send({"jsonrpc": "2.0", "id": self.number, "method": method, "params": parameters})
        for line in self.process.stdout:
            answer = json.loads(line)
            if answer.get("id") == self.number:
                return answer["result"]
        raise SystemExit("the launcher stopped")

    def call(self, tool, **arguments):
        result = self.request("tools/call", {"name": tool, "arguments": arguments})
        text = "\n".join(part.get("text", "") for part in result["content"])
        if result.get("isError"):
            raise SystemExit(f"FAIL - {tool}: {text}")
        return text, [part["type"] for part in result["content"]]

    def close(self):
        self.process.stdin.close()
        return self.process.wait(10)


def main():
    program = os.path.abspath(sys.argv[1])
    client = Client(program)
    name = None
    try:
        text, kinds = client.call("computer", action="screenshot")
        name = re.search(r"virdes-[0-9a-f]{6}", text).group()
        assert "image" in kinds, kinds
        print(f"ok   - desktop {name} starts and shows its screen")
        text, _ = client.call("browser_navigate", url="http://127.0.0.1:8080/start-page/index.html")
        assert "start-page" in text, text
        print("ok   - the browser starts, with its sandbox")
        client.call("desktop_manage", action="stop")
        text, _ = client.call("computer", action="screenshot")
        assert "runs again" in text, text
        print("ok   - it stops and starts again")
        assert client.close() == 0
    finally:
        if client.process.poll() is None:
            client.process.kill()
        if name:
            subprocess.run([program, "remove", name], input="y\n", text=True, check=True, stdout=subprocess.DEVNULL)
    print("Launcher check passed")


if __name__ == "__main__":
    main()
