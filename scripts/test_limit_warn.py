"""Tests for limit-warn.py: warns once per window at 80%, from the techspec's bot, never twice."""
import importlib.util
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(root):
    os.environ["LIMIT_ROOT"] = root
    os.environ["LIMIT_STATE"] = os.path.join(root, "state.json")
    spec = importlib.util.spec_from_file_location("lw", os.path.join(HERE, "limit-warn.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class LimitWarnTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        os.makedirs(self.root + "/root/grok-bridge")
        with open(self.root + "/root/grok-bridge/techspec.env", "w") as f:
            f.write("TELEGRAM_BOT_TOKEN=111:aaa\nALLOWED_CHAT=555,777\n")
        os.makedirs(self.root + "/root/.hermes")
        with open(self.root + "/root/.hermes/.env", "w") as f:
            f.write("TELEGRAM_BOT_TOKEN=222:bbb\nTELEGRAM_ALLOWED_USERS=999\n")
        self.m = load(self.root)
        self.sent = []

    def run_with(self, windows):
        return self.m.run(fetchers=(lambda: windows,), sender=lambda t, c, x: self.sent.append((t, c, x)))

    def test_below_threshold_is_quiet(self):
        self.run_with([("grok", "weekly", 79.9, time.time() + 86400)])
        self.assertEqual(self.sent, [])

    def test_warns_once_from_the_routes_techspec_bot(self):
        reset = time.time() + 3 * 86400
        self.run_with([("grok", "weekly", 81, reset)])
        self.assertEqual(len(self.sent), 1)
        token, chat, text = self.sent[0]
        self.assertEqual((token, chat), ("111:aaa", "555"))
        self.assertIn("Потрачено 81% недельного лимита подписки Grok", text)
        self.assertIn("grok.com/dashboard/usage", text)
        self.run_with([("grok", "weekly", 95, reset + 3)])  # same window, reset jitters by seconds
        self.assertEqual(len(self.sent), 1)

    def test_gpt_session_and_weekly_are_separate_windows(self):
        now = time.time()
        self.run_with([("gpt", "session", 85, now + 3600), ("gpt", "weekly", 90, now + 5 * 86400)])
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[0][:2], ("222:bbb", "999"))
        self.assertIn("ChatGPT → Настройки → Использование", self.sent[1][2])
        # next session window (after reset) warns again
        self.run_with([("gpt", "session", 85, now + 6 * 3600)])
        self.assertEqual(len(self.sent), 3)

    def test_one_route_failing_does_not_stop_the_other(self):
        def boom():
            raise RuntimeError("401")
        self.m.run(fetchers=(boom, lambda: [("gpt", "weekly", 99, time.time() + 86400)]),
                   sender=lambda t, c, x: self.sent.append(x))
        self.assertEqual(len(self.sent), 1)

    def test_no_bot_no_crash(self):
        os.remove(self.root + "/root/.hermes/.env")
        self.run_with([("gpt", "weekly", 99, time.time() + 86400)])
        self.assertEqual(self.sent, [])


class InstallerTest(unittest.TestCase):
    def test_installer_writes_half_hour_timer(self):
        import subprocess
        t = tempfile.mkdtemp()
        env = dict(os.environ, BIN=t + "/lw.py", UNIT_DIR=t, NO_SYSTEMCTL="1", LIMIT_ROOT=t, LIMIT_STATE=t + "/s.json")
        r = subprocess.run(["bash", os.path.join(HERE, "setup-limit-warn.sh")], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OnUnitActiveSec=30min", open(t + "/limit-warn.timer").read())
        self.assertIn("ExecStart=/usr/bin/python3 " + t + "/lw.py", open(t + "/limit-warn.service").read())
        self.assertIn("нет агентов на Grok или GPT", r.stdout)


if __name__ == "__main__":
    unittest.main()
