"""A link install fetches only the files SKILL.md names, and the files those name in turn.

A file it misses is never installed; one the agent then fetches by itself has no recorded hash,
and Butler's Platforms sync and duty close-out treat the skill as edited. These tests mirror the
Butler runtime's path rules, so every shipped reference and script must be reachable from SKILL.md.
"""
import pathlib
import posixpath
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Mirrors the Butler runtime's link-install matcher; `${BEVO_SKILLS_DIR:-...}/...` paths do not match.
BUNDLED_RE = re.compile(
    r"(?<![\w./~$-])(?:(?:~|\$HOME)/skills/[a-z0-9-]+/|skills/[a-z0-9-]+/)?"
    r"(references/[\w./-]+\.md|scripts/[\w./-]+\.(?:md|py|mjs))\b"
)
IMPORT_RE = re.compile(r"""\b(?:from|import)\s*\(?\s*(['"])(\.\.?/[^'"\\\n]*)\1""")


def link_bundle():
    found = {"SKILL.md"}
    queue = BUNDLED_RE.findall((ROOT / "SKILL.md").read_text())
    while queue:
        path = queue.pop(0)
        if path in found:
            continue
        found.add(path)
        text = (ROOT / path).read_text()
        if path.endswith(".md"):
            queue += BUNDLED_RE.findall(text)
        if path.endswith(".mjs"):
            queue += [posixpath.normpath(posixpath.join(posixpath.dirname(path), m[1]))
                      for m in IMPORT_RE.findall(text)]
    return found


def shipped():
    files = {f"references/{p.name}" for p in (ROOT / "references").glob("*.md")}
    return files | {f"scripts/{p.name}" for p in (ROOT / "scripts").iterdir() if p.suffix in (".py", ".mjs")}


class LinkBundleTest(unittest.TestCase):
    def test_every_reference_and_script_is_reachable_from_skill_md(self):
        self.assertEqual(sorted(shipped() - link_bundle()), [])

    def test_every_named_file_exists(self):
        for path in link_bundle():
            self.assertTrue((ROOT / path).is_file(), path)


if __name__ == "__main__":
    unittest.main()
