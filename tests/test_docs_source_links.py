"""SIMULATED: scripts/docs_source_links.py against a synthetic repository and a hand-written built site."""
import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "docs_source_links.py"
spec = importlib.util.spec_from_file_location("docs_source_links", SCRIPT)
links = importlib.util.module_from_spec(spec)
spec.loader.exec_module(links)

BASE = "https://example.invalid/OWNER/REPO/blob/main"


class SourceLinks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()
        (self.repo / "docs").mkdir()
        (self.repo / "AGENTS.md").write_text("agents\n")
        (self.repo / "README.md").write_text("readme\n")
        (self.repo / "tool.py").write_text("a\nb\n")

    def run_quietly(self, fn, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = fn(*args)
        return code, out.getvalue()

    def test_check_validates_reference_style_definitions(self):
        (self.repo / "docs" / "page.md").write_text(
            "See [the tool][tool] and [gone][gone].\n\n[tool]: ../tool.py#L2\n  [gone]: <../missing.py>\n")
        code, out = self.run_quietly(links.check, self.repo, self.repo / "docs")
        self.assertEqual(code, 1)
        self.assertIn("source links leaving docs/: 2", out)
        self.assertIn("docs/page.md:4: ../missing.py is not a file", out)

    def test_rewrite_maps_zensical_page_routes_back_to_markdown_sources(self):
        site = self.repo / "site"
        (site / "page").mkdir(parents=True)
        (site / "index.html").write_text("<html></html>")
        (site / "page" / "index.html").write_text(
            '<a href="../../AGENTS/">a</a><a href="../../">r</a><a href="../../tool.py#L1">t</a>')
        with mock.patch.dict(os.environ, {"CIPOOL_SOURCE_BASE_URL": BASE}):
            code, out = self.run_quietly(links.rewrite, self.repo, site, True)
        self.assertEqual(code, 0, out)
        html = (site / "page" / "index.html").read_text()
        self.assertIn(f'href="{BASE}/AGENTS.md"', html)
        self.assertIn(f'href="{BASE}/README.md"', html)
        self.assertIn(f'href="{BASE}/tool.py#L1"', html)

    def test_rewrite_still_rejects_a_route_with_no_source_file(self):
        site = self.repo / "site"
        (site / "page").mkdir(parents=True)
        (site / "index.html").write_text("<html></html>")
        (site / "page" / "index.html").write_text('<a href="../../MISSING/">m</a>')
        with mock.patch.dict(os.environ, {"CIPOOL_SOURCE_BASE_URL": BASE}):
            code, out = self.run_quietly(links.rewrite, self.repo, site, True)
        self.assertEqual(code, 1)
        self.assertIn("INVALID SOURCE LINK page/index.html: ../../MISSING/", out)


if __name__ == "__main__":
    unittest.main()
