#!/usr/bin/env python3
"""Replay recorded install plans after a container is recreated."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from install_broker import InstallManifest, SystemInstaller, normalize_plan


def describe(plan: object) -> str:
    if not isinstance(plan, dict):
        return "malformed plan"
    packages = plan.get("packages")
    names = packages if isinstance(packages, list) else [plan.get("path") or plan.get("name")]
    return f"{plan.get('kind')} {' '.join(str(name) for name in names)}"


def main(
    argv: list[str] | None = None, installer: SystemInstaller | None = None
) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", default="/var/lib/virdes/install-manifest.json")
    parser.add_argument("--home", default="/home/desktop")
    args = parser.parse_args(argv)
    home = Path(args.home)
    manifest = InstallManifest(Path(args.manifest))
    installer = installer or SystemInstaller(manifest)
    plans = manifest.load()
    print(f"Restoring {len(plans)} recorded install plan(s)", flush=True)
    failed = 0
    for saved_plan in plans:
        try:
            normalized = normalize_plan(saved_plan, home)
            if normalized != saved_plan:
                raise RuntimeError(
                    "persisted install plan no longer matches its source"
                )
            if installer.satisfied(normalized):
                continue
            installer.install(normalized, record=False)
        except Exception as error:
            failed += 1
            message = " ".join(str(error).split())
            print(f"restore: {describe(saved_plan)} failed: {message}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
