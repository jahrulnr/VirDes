import re
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).parents[1]
SKILLS = REPO_ROOT / "plugin" / "skills"
SKILL_NAMES = ("app-demo", "virtual-desktop")
MCP_TOOLS = ("desktop_info", "computer", "ui_inspect", "terminal", "storage", "record_screen")
SERVER_GO = REPO_ROOT / "computer-mcp" / "internal" / "mcpserver" / "server.go"


def _frontmatter(content: str) -> dict[str, str]:
    match = re.match(r"\A---\n(?P<header>.*?)\n---\n", content, re.DOTALL)
    assert match is not None, "SKILL.md must begin with YAML frontmatter"
    fields: dict[str, str] = {}
    for line in match.group("header").splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields


def _markdown_links(content: str) -> list[str]:
    return re.findall(r"\[[^\]]*\]\(([^)\s]+)\)", content)


class SkillDefinitionTests(unittest.TestCase):
    def each_skill(self):
        for name in SKILL_NAMES:
            with self.subTest(skill=name):
                root = SKILLS / name
                yield root, (root / "SKILL.md").read_text(encoding="utf-8")

    def test_frontmatter_is_minimal_and_valid(self):
        for root, content in self.each_skill():
            fields = _frontmatter(content)
            self.assertEqual(set(fields), {"name", "description"})
            self.assertEqual(fields["name"], root.name)
            self.assertLessEqual(len(fields["description"]), 1024)

    def test_relative_links_resolve_and_references_are_linked(self):
        for root, content in self.each_skill():
            linked = {
                link.split("#", 1)[0]
                for link in _markdown_links(content)
                if not link.startswith(("http://", "https://", "mailto:"))
            }
            for link in linked:
                self.assertTrue((root / link).is_file(), f"broken relative link: {link}")
            for reference in sorted(root.glob("references/*")):
                self.assertIn(
                    f"references/{reference.name}",
                    linked,
                    f"{reference.name} is not linked from SKILL.md",
                )

    def test_skill_stays_compact(self):
        for _, content in self.each_skill():
            self.assertLess(len(content.splitlines()), 150)

    def test_repository_has_one_source_for_each_skill(self):
        skills = {
            path
            for path in REPO_ROOT.rglob("SKILL.md")
            if "node_modules" not in path.parts and ".git" not in path.parts
        }
        self.assertEqual(skills, {SKILLS / name / "SKILL.md" for name in SKILL_NAMES})

    def test_skill_names_only_real_mcp_tools(self):
        content = (SKILLS / "virtual-desktop" / "SKILL.md").read_text(encoding="utf-8")
        server = SERVER_GO.read_text(encoding="utf-8")
        for tool in MCP_TOOLS:
            self.assertIn(tool, content, f"{tool} missing from SKILL.md")
            self.assertRegex(
                server,
                rf'Name: "{re.escape(tool)}"',
                f"{tool} missing from computer-mcp server.go",
            )

    def test_demo_skill_names_only_real_recording_modes(self):
        content = (SKILLS / "app-demo" / "SKILL.md").read_text(encoding="utf-8")
        service = (
            REPO_ROOT / "computer-mcp" / "internal" / "computer" / "service.go"
        ).read_text(encoding="utf-8")
        modes = set(re.findall(r"`([A-Z_]{5,})`", content))
        self.assertIn("REVIEW", modes)
        for mode in modes:
            self.assertIn(f'case "{mode}":', service)


if __name__ == "__main__":
    unittest.main()
