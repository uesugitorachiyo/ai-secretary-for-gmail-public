"""The private word guard: fictional words for the logic, and the owner's real list when it is present."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tools import check_private_terms as guard


class FindHitsTest(unittest.TestCase):
    def test_matches_case_insensitively_and_reports_positions_not_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            terms_file = Path(tmp) / "terms.txt"
            terms_file.write_text("# comment\n\nAcme Widgets\nzed@fictional.test\n", encoding="utf-8")
            terms = guard.load_terms(terms_file)
        self.assertEqual(terms, [(3, "acme widgets"), (4, "zed@fictional.test")])
        files = {
            "docs/a.md": b"line one\nWe met ACME widgets today.\n",
            "src/b.py": b"to = 'Zed@Fictional.test'\nclean line\n",
            "clean.md": b"nothing private here\n",
            "image.png": b"\x89PNG\0\0acme widgets",
        }
        self.assertEqual(guard.find_hits(terms, files), [("docs/a.md", 2, 3), ("src/b.py", 1, 4)])

    def test_output_never_prints_the_private_word(self):
        with tempfile.TemporaryDirectory() as tmp:
            terms_file = Path(tmp) / "terms.txt"
            terms_file.write_text("Secret Client Name\n", encoding="utf-8")
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"SECRETARY_PRIVATE_TERMS": str(terms_file)}), \
                    mock.patch.object(guard, "tracked_files", return_value={"x.md": b"about Secret Client Name\n"}), \
                    redirect_stdout(out):
                code = guard.main([])
        self.assertEqual(code, 1)
        self.assertIn("x.md:1: contains private word #1", out.getvalue())
        self.assertNotIn("secret client", out.getvalue().lower())

    def test_skips_without_a_list(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SECRETARY_PRIVATE_TERMS": "/nonexistent/terms.txt"}), redirect_stdout(out):
            self.assertEqual(guard.main([]), 0)
        self.assertIn("skipped", out.getvalue())

    def test_staged_mode_reads_staged_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            terms_file = Path(tmp) / "terms.txt"
            terms_file.write_text("Acme Widgets\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"SECRETARY_PRIVATE_TERMS": str(terms_file)}), \
                    mock.patch.object(guard, "tracked_files", return_value={}), \
                    mock.patch.object(guard, "staged_files", return_value={"new.md": b"Acme Widgets\n"}), \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(guard.main(["--staged"]), 1)
                self.assertEqual(guard.main([]), 0)


@unittest.skipUnless(guard.terms_path(), "no private word list on this machine")
class RepositoryIsCleanTest(unittest.TestCase):
    def test_no_tracked_file_contains_a_private_word(self):
        hits = guard.find_hits(guard.load_terms(guard.terms_path()), guard.tracked_files())
        self.assertEqual(hits, [], "remove private details from these files: " + ", ".join(f"{f}:{l}" for f, l, _ in hits))


if __name__ == "__main__":
    unittest.main()
