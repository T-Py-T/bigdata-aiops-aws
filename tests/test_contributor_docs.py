"""Keep internal provenance metadata out of contributor files (issue #44)."""

import re
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
CONTRIBUTOR_FILES = (
    "CONTRIBUTING.md",
    "SECURITY.md",
    ".github/dependabot.yml",
)
PROVENANCE_MARKERS = (
    "Tip cite",
    "Tip-cite",
    "steward remap",
    "Steward alignment",
    "Revision cited at open",
    "Ship 256",
)
REQUIRED_SECTIONS = {
    "CONTRIBUTING.md": (
        "# Contributing",
        "## Before you open a pull request",
        "## Security",
        "## Related documentation",
    ),
    "SECURITY.md": (
        "# Security policy",
        "## Report a vulnerability",
        "## Supported versions",
        "## Repository boundary",
        "## Related documentation",
    ),
}
REQUIRED_LINKS = {
    "CONTRIBUTING.md": (
        "README.md",
        ".github/dependabot.yml",
        "SECURITY.md",
        "LICENSE",
    ),
    "SECURITY.md": ("README.md", "CONTRIBUTING.md", "LICENSE"),
}
# Inline Markdown links only; the target stops at whitespace so an optional
# link title ("...") is not read as part of the path.
MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)[^)]*\)")


def read_text(relative_path):
    return (REPOSITORY_ROOT / relative_path).read_text(encoding="utf-8")


def relative_link_targets(markdown):
    targets = []
    for target in MARKDOWN_LINK.findall(markdown):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.IGNORECASE):
            continue
        path = target.split("#", 1)[0]
        if path:
            targets.append(path)
    return targets


class ContributorDocsTests(unittest.TestCase):
    def test_no_internal_provenance_markers(self):
        for relative_path in CONTRIBUTOR_FILES:
            text = read_text(relative_path)
            for marker in PROVENANCE_MARKERS:
                with self.subTest(file=relative_path, marker=marker):
                    self.assertNotIn(marker, text)

    def test_core_sections_are_retained(self):
        for relative_path, headings in REQUIRED_SECTIONS.items():
            lines = read_text(relative_path).splitlines()
            for heading in headings:
                with self.subTest(file=relative_path, heading=heading):
                    self.assertTrue(
                        heading in lines,
                        f"{relative_path} is missing heading {heading!r}",
                    )

    def test_required_relative_links_are_retained(self):
        for relative_path, expected in REQUIRED_LINKS.items():
            targets = relative_link_targets(read_text(relative_path))
            for target in expected:
                with self.subTest(file=relative_path, target=target):
                    self.assertIn(target, targets)

    def test_relative_links_resolve_to_existing_files(self):
        for relative_path in REQUIRED_LINKS:
            base = (REPOSITORY_ROOT / relative_path).parent
            for target in relative_link_targets(read_text(relative_path)):
                with self.subTest(file=relative_path, target=target):
                    self.assertTrue(
                        (base / target).is_file(),
                        f"{relative_path} links to missing file {target}",
                    )


if __name__ == "__main__":
    unittest.main()
