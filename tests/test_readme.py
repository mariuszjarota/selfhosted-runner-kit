"""Regression checks for the repository landing-page documentation."""

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
ENV_EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")
CONFIG = (ROOT / "app" / "config.py").read_text(encoding="utf-8")


class ReadmeTests(unittest.TestCase):
    def test_local_markdown_links_and_images_resolve(self):
        destinations = re.findall(r"!?(?:\[[^\]]*\])\(([^)]+)\)", README)
        for destination in destinations:
            target = destination.split("#", 1)[0]
            if not target or re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I):
                continue
            with self.subTest(destination=destination):
                self.assertTrue((ROOT / target).exists(), f"Broken README path: {target}")

    def test_documentation_guides_are_linked_directly(self):
        expected = (
            "docs/INSTALLATION.md",
            "docs/USAGE.md",
            "docs/SECURITY_AND_2FA.md",
            "docs/NOTIFICATIONS_AND_TTL.md",
            "docs/REMOTE_ACCESS.md",
            "docs/TROUBLESHOOTING.md",
            "docs/SECURITY_SCANNING.md",
        )
        for path in expected:
            with self.subTest(path=path):
                self.assertIn(f"]({path})", README)
                self.assertTrue((ROOT / path).is_file())

    def test_documented_configuration_defaults_match_runtime(self):
        for name, value in (("COOKIE_SECURE", "false"), ("MAX_RUNNERS", "1")):
            with self.subTest(variable=name):
                self.assertRegex(ENV_EXAMPLE, rf"(?m)^{name}={re.escape(value)}$")
                self.assertRegex(
                    CONFIG,
                    rf'{name}", "{re.escape(value)}"\)',
                )
                row = next(
                    line for line in README.splitlines()
                    if line.startswith(f"| {name} |")
                )
                self.assertTrue(row.endswith(f"| {value} |"), row)

    def test_ci_failure_badge_documents_its_scope_and_live_endpoint(self):
        self.assertIn("CI failures (main, 30d)", README)
        self.assertIn("security-status%2Fci-failures.json", README)
        self.assertIn("rolling 30-day UTC window", README)
        self.assertIn("unavailable", README)
        self.assertIn("actions/workflows/ci.yml?query=branch%3Amain", README)

    def test_readme_fenced_code_blocks_are_balanced(self):
        fences = [
            line for line in README.splitlines()
            if line.startswith("~~~") or line.startswith("```")
        ]
        self.assertEqual(len(fences) % 2, 0, "README contains an unclosed code fence")


if __name__ == "__main__":
    unittest.main()
