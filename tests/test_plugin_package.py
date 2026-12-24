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

    def test_mcp_definitions_match(self):
        claude = _load(PLUGIN / ".mcp.json")["mcpServers"]
        codex = _load(PLUGIN / "codex.mcp.json")["mcpServers"]
        self.assertEqual(set(claude), set(codex))
        self.assertEqual(set(claude), {"desktop", "browser"})
        self.assertTrue(claude["desktop"]["url"].startswith("${user_config.url}"))
        self.assertTrue(claude["browser"]["url"].startswith("${user_config.url}"))
        for servers in (claude, codex):
            desktop_url = servers["desktop"]["url"]
            browser_url = servers["browser"]["url"]
            self.assertTrue(desktop_url.endswith("/mcp"))
            self.assertNotIn("playwright", desktop_url)
            self.assertTrue(browser_url.endswith("/playwright/mcp"))

    def test_user_config_covers_template_keys(self):
        manifest = _load(PLUGIN / ".claude-plugin" / "plugin.json")
        user_config = manifest.get("userConfig") or {}
        mcp = (PLUGIN / ".mcp.json").read_text(encoding="utf-8")
        keys = set(re.findall(r"\$\{user_config\.([A-Za-z0-9_]+)\}", mcp))
        self.assertTrue(keys, "expected ${user_config.KEY} references")
        for key in keys:
            self.assertIn(key, user_config)
        token = user_config.get("token") or {}
        self.assertTrue(token.get("sensitive"))
        self.assertTrue(token.get("required"))
        self.assertNotIn("default", token)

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
