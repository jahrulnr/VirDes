import json
import re
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).parents[1]
PLUGIN = REPO_ROOT / "plugin"
CLAUDE_PLUGIN = REPO_ROOT / ".claude-plugin" / "marketplace.json"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class PluginPackageTests(unittest.TestCase):
    def test_plugin_manifests_agree(self):
        claude = _load(PLUGIN / ".claude-plugin" / "plugin.json")
        codex = _load(PLUGIN / ".codex-plugin" / "plugin.json")
        for key in ("name", "version", "description", "license"):
            self.assertEqual(claude.get(key), codex.get(key), key)
        self.assertTrue(claude.get("name"))

    def test_marketplace_entry_points_at_plugin(self):
        marketplace = _load(CLAUDE_PLUGIN)
        entries = marketplace.get("plugins") or []
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        source = REPO_ROOT / entry["source"]
        self.assertTrue(source.is_dir(), entry["source"])
        self.assertEqual(entry["name"], _load(PLUGIN / ".claude-plugin" / "plugin.json")["name"])

    def test_both_formats_start_the_released_launcher(self):
        version = _load(PLUGIN / ".claude-plugin" / "plugin.json")["version"]
        address = (
            "https://github.com/jahrulnr/virdes/releases/download/"
            f"v{version}/virdes-{version}.tgz"
        )
        for name in (".mcp.json", "codex.mcp.json"):
            servers = _load(PLUGIN / name)["mcpServers"]
            server = {"command": "npx", "args": ["-y", address]}
            if name == ".mcp.json":
                server["threadEnv"] = "VIRDES_SESSION"
            self.assertEqual(servers, {"desktop": server}, name)

    def test_plugin_names_no_other_release(self):
        version = _load(PLUGIN / ".claude-plugin" / "plugin.json")["version"]
        for path in PLUGIN.rglob("*"):
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="ignore")
                found = set(re.findall(r"releases/download/v([^/]+)/", text))
                self.assertLessEqual(found, {version}, path)

    def test_plugin_needs_no_settings(self):
        manifest = _load(PLUGIN / ".claude-plugin" / "plugin.json")
        self.assertNotIn("userConfig", manifest)

    def test_no_fixture_token_in_plugin(self):
        for path in PLUGIN.rglob("*"):
            if path.is_file():
                self.assertNotIn(
                    "test-mcp-auth-token-change-me",
                    path.read_text(encoding="utf-8", errors="ignore"),
                    path,
                )


if __name__ == "__main__":
    unittest.main()
