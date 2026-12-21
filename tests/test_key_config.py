"""Integration checks with a temporary configuration and simulated systemd."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from bot.diagnostics import setup_summary
from bot.funpay_probe import status_from_environment


class KeyConfigTests(unittest.TestCase):
    def test_saved_but_not_loaded(self):
        opener = Mock()
        with patch.dict(os.environ, {}, clear=True), patch.object(
            Path, "is_file", return_value=True
        ):
            result = status_from_environment(opener=opener)
            self.assertIn("--apply", result)
            self.assertIn("не получил ключ", result)
            self.assertIn("--apply", setup_summary())
        opener.open.assert_not_called()

    def test_invalid_key(self):
        result = status_from_environment({"FUNPAY_GOLDEN_KEY": "bad-value"})
        self.assertIn("формата", result)
        self.assertNotIn("bad-value", result)

    def test_monitor_independent_of_login(self):
        settings = Mock()
        settings.list_admins.return_value = []
        settings.monitor_enabled.return_value = True
        result = setup_summary(settings, {"FUNPAY_GOLDEN_KEY": "X" * 32})
        self.assertIn("ключ загружен", result)
        self.assertIn("заказов: включён", result)
        self.assertNotIn("X" * 32, result)
        self.assertNotIn("ещё не подключены", result)


@unittest.skipUnless(os.name == "posix", "Linux setup")
class ApplyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.key = "x" * 32
        self.config = self.root / "funpay.env"
        self.config.write_text("FUNPAY_GOLDEN_KEY=" + self.key + "\n")
        self.log = self.root / "calls"
        self.drop = self.root / "service.d/90-funpay-key.conf"
        source = (
            Path(__file__).resolve().parents[1] / "scripts/configure_funpay.sh"
        ).read_text()
        source = source.replace("/etc/funpayrus", str(self.root)).replace(
            "/etc/systemd/system/funpayrus.service.d", str(self.drop.parent)
        )
        source = source.replace('"$EUID"', "0").replace(
            "/dev/tty", str(self.root / "input")
        )
        self.script = self.root / "test.sh"
        self.script.write_text("""
getent() { return 0; }
chown() { return 0; }
systemctl() {
    echo "$*" >> "$CALLS"
    if [[ "$1" == show ]]; then echo "$FILES"; fi
    if [[ "$1" == restart && "$FAIL" == 1 ]]; then return 1; fi
    return 0
}
""" + source)

    def invoke(self, *args, legacy=False, fail=False):
        result = subprocess.run(
            ["bash", str(self.script), *args],
            text=True,
            capture_output=True,
            env=dict(
                os.environ,
                CALLS=str(self.log),
                FILES="" if legacy else str(self.config) + " (ignore_errors=yes)",
                FAIL=str(int(fail)),
            ),
        )
        self.assertNotIn(self.key, result.stdout + result.stderr)
        return result

    def test_existing(self):
        self.assertEqual(self.invoke("--apply").returncode, 0)
        self.assertIn("restart funpayrus.service", self.log.read_text())
        self.assertFalse(self.drop.exists())

    def test_old_unit(self):
        self.assertEqual(self.invoke("--apply", legacy=True).returncode, 0)
        self.assertIn("EnvironmentFile=-" + str(self.config), self.drop.read_text())
        self.assertNotIn(self.key, self.drop.read_text())

    def test_save_and_restart(self):
        self.config.unlink()
        (self.root / "input").write_text(self.key + "\n")
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(
            self.config.read_text(), "FUNPAY_GOLDEN_KEY=" + self.key + "\n"
        )
        self.assertIn("restart funpayrus.service", self.log.read_text())

    def test_missing_and_duplicate(self):
        self.config.write_text(self.config.read_text() * 2)
        self.assertNotEqual(self.invoke("--apply").returncode, 0)
        self.config.unlink()
        self.assertNotEqual(self.invoke("--apply").returncode, 0)
        self.assertFalse(self.log.exists())

    def test_restart_failure(self):
        self.assertNotEqual(self.invoke("--apply", fail=True).returncode, 0)

    def test_remove(self):
        self.assertEqual(self.invoke("--remove").returncode, 0)
        self.assertFalse(self.config.exists())
        self.assertIn("try-restart", self.log.read_text())
