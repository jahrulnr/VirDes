#!/usr/bin/env python3
"""Do what docs/INTEGRATION.md tells a host to do, using only its own commands.

Runs the `bash` blocks of the document in one shell, plus an update in the middle,
and removes everything again. Usage: tests/integration-check.py IMAGE
"""

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

DOCUMENT = Path(__file__).parents[1] / "docs/INTEGRATION.md"
MARK = "integration-check"


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 64
    text = DOCUMENT.read_text(encoding="utf-8")
    blocks = re.findall(r"^```bash\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)
    (docker, version, secrets, start, ready, tool, results, stop, remove_old, remove) = blocks
    file = f"/home/desktop/{MARK}"
    steps = [
        ("1 Docker", docker),
        ("2 install", version + secrets),
        ("3 create", start),
        ("3 again: safe to repeat", start),
        ("4 ready", ready),
        ("5 a tool call", tool),
        ("6 screen and results", results),
        ("  (a file and a setting of the user)", f'docker exec --user desktop "$NAME" touch {file}\n'),
        ("7 stop", stop),
        ("3 start after a stop", start + ready),
        ("7 update", remove_old + start + ready),
        ("  (the file is still there)", f'docker exec "$NAME" ls {file}\n'),
        ("7 remove", remove),
        ("  (nothing is left)", 'docker ps -aq --filter "name=$NAME"; '
         'docker volume ls -q --filter "name=$NAME"; test ! -e "$SECRETS"\n'),
    ]
    with tempfile.TemporaryDirectory() as folder:
        script = Path(folder, "host.sh")
        lines = ["set -eu\n"]
        for title, block in steps:
            lines += [f"echo; echo '=== {title}'\n", block]
        script.write_text("".join(lines), encoding="utf-8")
        name = f"virdes-{MARK}-{os.getpid()}"
        environ = {
            **os.environ,
            "VIRDES_IMAGE": sys.argv[1],
            "VIRDES_NAME": name,
            "VIRDES_SECRETS": str(Path(folder, "virdes.env")),
        }
        result = subprocess.run(["bash", str(script)], cwd=folder, env=environ)
        if result.returncode:
            print(f"\nFAILED with exit code {result.returncode}", file=sys.stderr)
            subprocess.run(["docker", "logs", "--tail", "40", name])
            subprocess.run(["docker", "rm", "--force", name])
            subprocess.run(["docker", "volume", "rm", f"{name}-home", f"{name}-state"])
        else:
            print("\nThe document works")
        return result.returncode


if __name__ == "__main__":
    sys.exit(main())
