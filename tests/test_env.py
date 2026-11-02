"""Tests for the `.env` reader.

Run: .venv/bin/python -m unittest discover -s tests -v

The properties worth protecting here are the ones that keep secrets intact: no `$`
expansion, no `#` truncation, quotes stripped, a real environment variable never
silently overridden by the file, and nothing ever echoed to stdout.
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.env import load_env_file  # noqa: E402


class EnvFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / ".env"
        self._saved = dict(os.environ)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._saved)
        self.tmp.cleanup()

    def write(self, text: str) -> Path:
        self.path.write_text(text, encoding="utf-8")
        return self.path

    def test_basic_pairs(self) -> None:
        self.write("ECOVACS_EMAIL=a@b.c\nECOVACS_COUNTRY=FR\n")
        load_env_file(self.path)
        self.assertEqual(os.environ["ECOVACS_EMAIL"], "a@b.c")
        self.assertEqual(os.environ["ECOVACS_COUNTRY"], "FR")

    def test_dollar_is_literal_not_expanded(self) -> None:
        self.write("ECOVACS_PASSWORD=pa$HOME${USER}ss\n")
        load_env_file(self.path)
        self.assertEqual(os.environ["ECOVACS_PASSWORD"], "pa$HOME${USER}ss")

    def test_hash_inside_value_is_kept(self) -> None:
        self.write("ECOVACS_PASSWORD=abc#def\n")
        load_env_file(self.path)
        self.assertEqual(os.environ["ECOVACS_PASSWORD"], "abc#def")

    def test_comment_lines_ignored(self) -> None:
        self.write("# ECOVACS_PASSWORD=nope\nECOVACS_EMAIL=real@x.y\n")
        load_env_file(self.path)
        self.assertNotIn("ECOVACS_PASSWORD", os.environ)
        self.assertEqual(os.environ["ECOVACS_EMAIL"], "real@x.y")

    def test_quotes_stripped(self) -> None:
        self.write('A="a b"\nB=\'c d\'\n')
        load_env_file(self.path)
        self.assertEqual(os.environ["A"], "a b")
        self.assertEqual(os.environ["B"], "c d")

    def test_real_env_wins(self) -> None:
        os.environ["ECOVACS_PASSWORD"] = "from-shell"
        self.write("ECOVACS_PASSWORD=from-file\n")
        load_env_file(self.path)
        self.assertEqual(os.environ["ECOVACS_PASSWORD"], "from-shell")

    def test_malformed_lines_do_not_raise(self) -> None:
        self.write("nonsense line\n=novalue\nOK=1\n\n   \n")
        load_env_file(self.path)
        self.assertEqual(os.environ["OK"], "1")

    def test_missing_file_is_not_an_error(self) -> None:
        self.assertIsNone(load_env_file(Path(self.tmp.name) / "absent.env"))

    def test_values_are_never_printed(self) -> None:
        self.write("ECOVACS_PASSWORD=supersecret\n")
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            load_env_file(self.path)
        self.assertNotIn("supersecret", out.getvalue() + err.getvalue())

    def test_loose_permissions_warn_without_leaking(self) -> None:
        self.write("ECOVACS_PASSWORD=supersecret\n")
        self.path.chmod(0o644)
        err = StringIO()
        with redirect_stderr(err):
            load_env_file(self.path)
        self.assertIn("chmod 600", err.getvalue())
        self.assertNotIn("supersecret", err.getvalue())

    def test_tight_permissions_are_silent(self) -> None:
        self.write("ECOVACS_PASSWORD=supersecret\n")
        self.path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        err = StringIO()
        with redirect_stderr(err):
            load_env_file(self.path)
        self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
