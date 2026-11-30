"""Guard local authentication material against accidental inclusion in releases."""

import re
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
GIT = shutil.which("git")
CREDENTIAL_PATHS = (
    ".env",
    ".so1_state.json",
    ".so1_token.txt",
    ".so1_http_fixture.json",
    ".so1_http_fixture.tmp",
    "ops/app_env.ps1",
    "ops/app_env.local.ps1",
)
SESSION_FILE = re.compile(
    r"(?:^|/)(?:\.env|\.so1_state\.json|\.so1_token\.txt|"
    r"\.so1_http_.*\.(?:json|tmp))$",
    re.IGNORECASE,
)


@unittest.skipUnless(GIT and (ROOT / ".git").exists(), "Git checkout required")
class RuntimeCredentialHygieneTests(unittest.TestCase):
    def test_local_credentials_are_ignored(self):
        for path in CREDENTIAL_PATHS:
            with self.subTest(path=path):
                result = subprocess.run(
                    [GIT, "-C", str(ROOT), "check-ignore", "--no-index", "-q", "--", path],
                    capture_output=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, "credential ignore rule missing")

    def test_runtime_credentials_are_not_tracked(self):
        result = subprocess.run(
            [GIT, "-C", str(ROOT), "ls-files", "-z"],
            capture_output=True, check=True, timeout=15,
        )
        tracked = result.stdout.decode("utf-8", errors="surrogateescape").split("\0")
        local_env = {"ops/app_env.ps1", "ops/app_env.local.ps1"}
        count = sum(
            bool(SESSION_FILE.search(path)) or path.casefold() in local_env
            for path in tracked
        )
        # Do not echo filenames: legacy snapshots may contain account names.
        self.assertEqual(count, 0, "Tracked runtime credential files detected")


if __name__ == "__main__":
    unittest.main()
