import re
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).parents[1]
SKILL_ROOT = REPO_ROOT / "plugin" / "skills" / "virtual-desktop"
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
    def test_frontmatter_is_minimal_and_valid(self):
        content = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
        fields = _frontmatter(content)
        self.assertEqual(set(fields), {"name", "description"})
        self.assertEqual(fields["name"], "virtual-desktop")
        self.assertEqual(fields["name"], SKILL_ROOT.name)
        self.assertLessEqual(len(fields["description"]), 1024)

    def test_relative_links_resolve_and_references_are_linked(self):
        content = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
        links = [link for link in _markdown_links(content) if not link.startswith(("http://", "https://", "mailto:"))]
        self.assertTrue(links, "SKILL.md should link its references")
        for link in links:
            self.assertTrue(
                (SKILL_ROOT / link.split("#", 1)[0]).is_file(),
                f"broken relative link: {link}",
            )
        linked = {link.split("#", 1)[0] for link in links}
        references = SKILL_ROOT / "references"
        for reference in sorted(references.iterdir()):
            self.assertIn(
                f"references/{reference.name}",
                linked,
                f"{reference.name} is not linked from SKILL.md",
            )

    def test_skill_stays_compact(self):
        lines = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8").splitlines()
        self.assertLess(len(lines), 150)

    def test_repository_has_exactly_one_skill(self):
        skills = [
            path
            for path in REPO_ROOT.rglob("SKILL.md")
            if "node_modules" not in path.parts and ".git" not in path.parts
        ]
        self.assertEqual(skills, [SKILL_ROOT / "SKILL.md"])

    def test_skill_names_only_real_mcp_tools(self):
        content = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
        server = SERVER_GO.read_text(encoding="utf-8")
        for tool in (
            "desktop_info",
            "computer",
            "ui_inspect",
            "terminal",
            "storage",
            "record_screen",
        ):
            self.assertIn(tool, content, f"{tool} missing from SKILL.md")
            self.assertRegex(
                server,
                rf'Name: "{re.escape(tool)}"',
                f"{tool} missing from computer-mcp server.go",
            )


if __name__ == "__main__":
    unittest.main()
