import json
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


ROOT = Path(__file__).parents[1]
PANEL_CONFIG = (
    ROOT
    / "desktop/home/.config/xfce4/xfconf/xfce-perchannel-xml/xfce4-panel.xml"
)
ENTRYPOINT = ROOT / "desktop/scripts/entrypoint.sh"
PLAYWRIGHT_CONFIG = ROOT / "desktop/config/playwright.json"
CHROMIUM_RELAY = ROOT / "desktop/config/chromium-relay"
XVFB_CONFIGS = (
    ROOT / "desktop/config/supervisord.conf",
    ROOT / "desktop/scripts/run-native.sh",
)


class DesktopShowcaseDefaultsTests(unittest.TestCase):
    def test_launcher_panel_hides_when_an_app_overlaps_it(self):
        root = ET.parse(PANEL_CONFIG).getroot()
        panel = root.find(".//property[@name='panel-2']")
        self.assertIsNotNone(panel)

        properties = {
            prop.attrib["name"]: prop.attrib for prop in panel.findall("property")
        }
        self.assertEqual(properties["autohide-behavior"]["value"], "1")

    def test_existing_desktop_volumes_receive_the_panel_update(self):
        entrypoint = ENTRYPOINT.read_text()
        self.assertIn(".relay-xfce-v2", entrypoint)
        self.assertIn("install -D -m 0644", entrypoint)
        self.assertIn(
            "/opt/relay/home-template/.config/xfce4/xfconf/"
            "xfce-perchannel-xml/xfce4-panel.xml",
            entrypoint,
        )

    def test_chromium_defaults_are_inset_for_showcase(self):
        # Playwright attaches to the shared visible Chromium over CDP; the
        # profile, DevTools endpoint, and window geometry live in the
        # chromium.d drop-in sourced by every container Chromium launch.
        config = json.loads(PLAYWRIGHT_CONFIG.read_text())
        browser = config["browser"]
        self.assertEqual(browser["browserName"], "chromium")
        self.assertEqual(browser["cdpEndpoint"], "http://127.0.0.1:9222")
        self.assertNotIn("userDataDir", browser)
        self.assertNotIn("launchOptions", browser)
        self.assertNotIn("contextOptions", browser)

        relay_flags = CHROMIUM_RELAY.read_text()
        self.assertIn("--window-size=1100,680", relay_flags)
        self.assertIn("--window-position=170,60", relay_flags)
        self.assertIn("--user-data-dir=/home/desktop/.config/chromium", relay_flags)
        self.assertIn("--remote-debugging-address=127.0.0.1", relay_flags)
        self.assertIn("--remote-debugging-port=9222", relay_flags)

    def test_xvfb_uses_showcase_dpi(self):
        for config_path in XVFB_CONFIGS:
            self.assertIn("-dpi 80", config_path.read_text())


if __name__ == "__main__":
    unittest.main()
