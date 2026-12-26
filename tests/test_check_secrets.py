import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import check_secrets  # noqa: E402


class CheckSecretsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_detects_standard_and_auth_gemini_keys_without_printing_values(self):
        # Built at runtime so this test file never triggers secret scanners.
        standard_key = "AIza" + "SyDummyStandardKeyForTests0123456789"
        auth_key = "AQ." + "Ab8RN6DummyAuthKeyForTests0123456789"
        sample = self.root / "notes.txt"
        sample.write_text(
            f"old={standard_key}\nnew={auth_key}\n",
            encoding="utf-8",
        )

        findings = check_secrets.scan_paths([sample])

        self.assertEqual(len(findings), 2)
        joined = "\n".join(findings)
        self.assertNotIn(standard_key, joined)
        self.assertNotIn(auth_key, joined)

    def test_flags_dot_env_and_suffix_env_files_but_allows_example(self):
        dot_env = self.root / ".env"
        dot_env_local = self.root / ".env.local"
        prod_env = self.root / "prod.env"
        example = self.root / ".env.example"
        for path in (dot_env, dot_env_local, prod_env, example):
            path.write_text("KEY=placeholder\n", encoding="utf-8")

        findings = check_secrets.scan_paths([dot_env, dot_env_local, prod_env, example])

        self.assertEqual(len(findings), 3)
        joined = "\n".join(findings)
        self.assertIn("prod.env", joined)
        self.assertNotIn(".env.example", joined)

    def test_scans_non_utf8_utf16_and_reports_unreadable_files(self):
        auth_key = "AQ." + "Ab8RN6DummyAuthKeyForEncodingTest01234"
        sjis_file = self.root / "sjis.log"
        sjis_file.write_bytes(f"日本語メモ {auth_key}\n".encode("cp932"))

        utf16_file = self.root / "utf16.txt"
        utf16_file.write_bytes(f"key={auth_key}\n".encode("utf-16"))

        utf16le_nobom = self.root / "utf16le_nobom.txt"
        utf16le_nobom.write_bytes(f"key={auth_key}\n".encode("utf-16-le"))

        unreadable = self.root / "unreadable.txt"
        unreadable.write_text("placeholder\n", encoding="utf-8")
        unreadable.chmod(0o000)
        self.addCleanup(unreadable.chmod, 0o600)

        findings = check_secrets.scan_paths(
            [sjis_file, utf16_file, utf16le_nobom, unreadable]
        )

        self.assertEqual(len(findings), 4)
        joined = "\n".join(findings)
        for name in ("sjis.log", "utf16.txt", "utf16le_nobom.txt", "unreadable.txt"):
            self.assertIn(name, joined)
        self.assertNotIn(auth_key, joined)

    def test_git_range_catches_secret_and_env_removed_in_later_commit(self):
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }

        def git(*args: str) -> None:
            subprocess.run(
                ["git", *args],
                cwd=self.root,
                env=git_env,
                check=True,
                capture_output=True,
            )

        git("init", "-q")
        (self.root / "notes.txt").write_text("clean\n", encoding="utf-8")
        git("add", "notes.txt")
        git("commit", "-q", "-m", "base")

        leaked = "AQ." + "Ab8RN6DummyCommitLeakKeyForTest012345"
        cr_leaked = "AIza" + "SyDummyCrOnlyLine2KeyForTest0123456"
        (self.root / "notes.txt").write_text(f"token={leaked}\n", encoding="utf-8")
        (self.root / "cr_only.txt").write_bytes(
            b"line1\r" + f"token={cr_leaked}\r".encode()
        )
        (self.root / "prod.env").write_text("SECRET=1\n", encoding="utf-8")
        git("add", "notes.txt", "cr_only.txt", "prod.env")
        git("commit", "-q", "-m", "accidental leak")

        (self.root / "notes.txt").write_text("clean again\n", encoding="utf-8")
        (self.root / "cr_only.txt").unlink()
        (self.root / "prod.env").unlink()
        git("add", "-A")
        git("commit", "-q", "-m", "remove leak")

        stderr = io.StringIO()
        prev_cwd = Path.cwd()
        os.chdir(self.root)
        try:
            with redirect_stderr(stderr):
                code = check_secrets.main(["--git-range", "HEAD~2..HEAD"])
        finally:
            os.chdir(prev_cwd)

        output = stderr.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("notes.txt", output)
        self.assertIn("cr_only.txt", output)
        self.assertIn("prod.env", output)
        self.assertNotIn(leaked, output)
        self.assertNotIn(cr_leaked, output)


if __name__ == "__main__":
    unittest.main()
