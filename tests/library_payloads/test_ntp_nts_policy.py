"""Exercise the NTS opt-in through the daemon's normal start command."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ts/build/packages/ntpd/build/extra/etc/init.d/ntpconf"
TIMESYNCD_GUARD = (
    ROOT / "ts/build/packages/systemd/build/extra/etc/systemd/system"
    / "systemd-timesyncd.service.d/20-nts-policy.conf"
)


class NtpPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ts-nts-policy-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.sources = self.root / "ntp-nts.servers"
        self.config = self.root / "nts.conf"
        self.legacy = self.root / "ntp.conf"
        self.log = self.root / "started"
        self.command = self.root / "ntpconf"
        self.daemon = self.root / "ntpd"
        self.command.write_text(
            SCRIPT.read_text()
            .replace("/etc/ntp-nts.servers", str(self.sources))
            .replace("/run/thinstation-ntp/ntp.conf", str(self.config))
            .replace("/etc/ntp.conf", str(self.legacy))
            .replace("/usr/bin/ntpd", str(self.daemon))
        )
        (self.root / "common").write_text(
            'echo loaded >> "$NTP_TEST_LOG"\nNET_TIME_SERVER=legacy.example\n'
        )
        self.daemon.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >> "$NTP_TEST_LOG"\n')
        self.daemon.chmod(0o700)
        real_stat = shutil.which("stat")
        self.assertIsNotNone(real_stat)
        fake_stat = self.root / "stat"
        fake_stat.write_text(
            '#!/bin/sh\n'
            f'mode=$("{real_stat}" -c %a -- "$4") || exit $?\n'
            'printf "%s:%s\\n" "$NTP_TEST_UID" "$mode"\n'
        )
        fake_stat.chmod(0o700)
        self.env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}",
                        NTP_TEST_LOG=str(self.log), NTP_TEST_UID="0")

    def start_daemon(self):
        return subprocess.run(
            ["sh", str(self.command), "daemon"], env=self.env,
            text=True, capture_output=True, timeout=10,
        )

    def test_ordinary_ntp_runs_without_local_policy(self):
        self.legacy.touch()
        result = self.start_daemon()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(self.legacy.read_text(), r"^server legacy\.example(?: iburst)?\n$")
        self.assertIn("loaded", self.log.read_text().splitlines())
        self.assertNotIn("-c", self.log.read_text().splitlines())
        self.assertFalse(self.config.exists())

    def test_trusted_legacy_file_and_network_profile_are_bypassed_in_nts_mode(self):
        self.legacy.write_text("server legacy.example iburst\n")
        self.sources.write_text("# Approved time servers\n\nclock-one.example\nclock-two.example")
        result = self.start_daemon()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            [line for line in self.config.read_text().splitlines() if line.startswith("server ")],
            ["server clock-one.example iburst nts", "server clock-two.example iburst nts"],
        )
        self.assertEqual(self.log.read_text().splitlines()[-2:], ["-c", str(self.config)])
        self.assertNotIn("loaded", self.log.read_text())
        self.assertEqual(self.legacy.read_text(), "server legacy.example iburst\n")

    def test_invalid_policy_stops_daemon_instead_of_falling_back(self):
        self.config.write_text("server previous.example iburst nts\n")
        self.legacy.touch()
        for contents in ("", "# comments only\n", "clock.example noval\n",
                         "clock.example\nserver attacker.example\n", "192.0.2.5\n"):
            with self.subTest(contents=contents):
                self.sources.write_text(contents)
                result = self.start_daemon()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.log.exists())
                self.assertEqual(self.legacy.read_text(), "")

    def test_untrusted_policy_stops_daemon(self):
        self.sources.write_text("clock.example\n")
        self.sources.chmod(0o666)
        self.assertNotEqual(self.start_daemon().returncode, 0)
        self.sources.chmod(0o644)
        self.env["NTP_TEST_UID"] = "1000"
        self.assertNotEqual(self.start_daemon().returncode, 0)
        self.sources.unlink()
        self.sources.symlink_to(self.root / "missing")
        self.assertNotEqual(self.start_daemon().returncode, 0)
        self.assertFalse(self.log.exists())

    def test_nts_mode_skips_legacy_rtc_hook(self):
        self.sources.write_text("clock.example\n")
        result = subprocess.run(
            ["sh", str(self.command), "update_rtc"], env=self.env,
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.log.exists())

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze required")
    def test_timesyncd_condition_blocks_regular_and_dangling_policy(self):
        conditions = [
            line.replace("/etc/ntp-nts.servers", str(self.sources))
            for line in TIMESYNCD_GUARD.read_text().splitlines()
            if line.startswith("Condition")
        ]
        for kind in ("absent", "regular", "dangling"):
            with self.subTest(kind=kind):
                if kind == "regular":
                    self.sources.touch()
                if kind == "dangling":
                    self.sources.unlink()
                    self.sources.symlink_to(self.root / "missing")
                result = subprocess.run(
                    ["systemd-analyze", "condition", *conditions],
                    text=True, capture_output=True, timeout=10,
                )
                self.assertEqual(result.returncode == 0, kind == "absent", result.stderr)


if __name__ == "__main__":
    unittest.main()
