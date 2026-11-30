import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.ui_js_validation import check_javascript


class UiJsValidationTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.script = Path(root.name) / "fixture.js"
        self.script.write_text("const fixture = 1;", encoding="utf-8")

    def test_ci_requires_node(self):
        with patch("tests.ui_js_validation.shutil.which", return_value=None), \
                patch("tests.ui_js_validation.subprocess.run") as run:
            with self.assertRaises(SystemExit):
                check_javascript([self.script])
            run.assert_not_called()

    def test_offline_preflight_can_omit_only_missing_node(self):
        with patch("tests.ui_js_validation.shutil.which", return_value=None), \
                patch("tests.ui_js_validation.subprocess.run") as run:
            check_javascript([self.script], allow_missing_node=True)
            run.assert_not_called()
            with self.assertRaises(FileNotFoundError):
                check_javascript([self.script.with_name("missing.js")], allow_missing_node=True)

    def test_available_node_is_used_even_in_offline_mode(self):
        with patch("tests.ui_js_validation.shutil.which", return_value="fixture-node"), \
                patch("tests.ui_js_validation.subprocess.run") as run:
            check_javascript([self.script], allow_missing_node=True)
            run.assert_called_once_with(["fixture-node", "--check", str(self.script)], check=True)

    def test_syntax_failure_is_never_suppressed(self):
        with patch("tests.ui_js_validation.shutil.which", return_value="fixture-node"), \
                patch("tests.ui_js_validation.subprocess.run",
                      side_effect=subprocess.CalledProcessError(1, "fixture-node")):
            with self.assertRaises(subprocess.CalledProcessError):
                check_javascript([self.script], allow_missing_node=True)


if __name__ == "__main__":
    unittest.main()
