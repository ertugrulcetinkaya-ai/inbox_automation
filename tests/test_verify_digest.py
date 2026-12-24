import subprocess
import sys
import unittest
from pathlib import Path

from scripts.verify_digest import CHECKS, child_environment, leak_problems


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "verify_digest.py"


class VerifyDigestTests(unittest.TestCase):
    def test_all_digest_commands_verify_end_to_end(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPT)], capture_output=True, text=True, timeout=120, check=False
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"{len(CHECKS)}/{len(CHECKS)} kontrol geçti", result.stdout)

    def test_child_environment_drops_real_credentials_and_paths(self):
        root = Path("/synthetic")
        env = child_environment(root, {
            "PATH": "/bin",
            "HOME": "/real/home",
            "TELEGRAM_ENV_FILE": "/real/telegram.env",
            "GMAIL_TOKEN_FILE": "/real/token.json",
            "GMAIL_CACHE_FILE": "/real/cache.sqlite3",
            "MAIL_DIGEST_TARGET_EMAIL": "real@example.com",
        })

        self.assertEqual(env["PATH"], "/bin")
        self.assertEqual(env["HOME"], str(root / "home"))
        self.assertEqual(env["MAIL_DIGEST_TARGET_EMAIL"], "user@example.com")
        self.assertFalse([name for name in env if name.startswith(("TELEGRAM_", "GMAIL_"))])

    def test_private_values_are_reported_in_messages_and_logs(self):
        self.assertEqual(leak_problems(["Bugün toplantı yok."], "START"), [])
        self.assertEqual(len(leak_problems(["GIZLI-GOVDE"], "user@example.com")), 2)


if __name__ == "__main__":
    unittest.main()
