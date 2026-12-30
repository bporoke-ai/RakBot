"""Offline checks for «Дядя Слава рек» (rip_quest post-story chain). No processes, no network."""
import configparser
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from slava import post_story


class AvailabilityTests(unittest.TestCase):
    def test_skipped_off_windows_without_starting_anything(self):
        with patch.dict(os.environ, {}, clear=False), \
                patch.object(post_story.subprocess, "Popen") as popen:
            ok, reason = post_story.availability(platform="linux")
            result = post_story.dyadya_slava_rek(nick="Ivan_Petrov", password="x", host="1.2.3.4", port=5125,
                                                 log=lambda _line: None, platform="linux")
        self.assertFalse(ok)
        self.assertIn("Windows", reason)
        self.assertEqual(result["status"], "skipped")
        popen.assert_not_called()

    def test_switch_disables_chain(self):
        with patch.dict(os.environ, {post_story.SWITCH_ENV: "0"}):
            ok, reason = post_story.availability(platform="win32")
        self.assertFalse(ok)
        self.assertIn(post_story.SWITCH_ENV, reason)

    def test_windows_requires_vendored_files(self):
        with patch.dict(os.environ, {}, clear=False), \
                patch.object(post_story, "CLIENT_EXE", Path("/nonexistent/raksamp.exe")):
            os.environ.pop(post_story.SWITCH_ENV, None)
            ok, reason = post_story.availability(platform="win32")
        self.assertFalse(ok)
        self.assertIn("raksamp.exe", reason)

    def test_vendored_archive_is_present(self):
        self.assertTrue(post_story.RELAY_MAIN.is_file())
        self.assertTrue(post_story.CLIENT_TEMPLATE.is_file())
        self.assertTrue(post_story.CLIENT_EXE.is_file())
        self.assertTrue((post_story.RELAY_DIR / "scripts" / "tutorial.py").is_file())


class ProxyTests(unittest.TestCase):
    def test_parse_socks5_url(self):
        self.assertEqual(post_story.parse_proxy("socks5://user:pa:ss@10.0.0.5:1080"),
                         {"host": "10.0.0.5", "port": 1080, "user": "user", "password": "pa:ss"})

    def test_empty_means_no_proxy(self):
        self.assertIsNone(post_story.parse_proxy(None))
        self.assertIsNone(post_story.parse_proxy(""))

    def test_rejects_other_schemes_and_missing_port(self):
        with self.assertRaises(ValueError):
            post_story.parse_proxy("http://10.0.0.5:8080")
        with self.assertRaises(ValueError):
            post_story.parse_proxy("socks5://10.0.0.5")


class ValidationTests(unittest.TestCase):
    def test_nick_matches_rakbot_format(self):
        post_story.validate("Ivan_Petrov", "secret", "80.66.82.19", 7030)
        for bad in ("1abc", "ab", "Ivan Petrov", "", "Иван"):
            with self.subTest(nick=bad), self.assertRaises(ValueError):
                post_story.validate(bad, "secret", "80.66.82.19", 7030)

    def test_password_host_and_port(self):
        with self.assertRaises(ValueError):
            post_story.validate("Ivan_Petrov", "", "80.66.82.19", 7030)
        with self.assertRaises(ValueError):
            post_story.validate("Ivan_Petrov", "x", "not-an-ip", 7030)
        with self.assertRaises(ValueError):
            post_story.validate("Ivan_Petrov", "x", "80.66.82.19", 70000)


class ConfigTests(unittest.TestCase):
    def test_relay_ini_without_proxy(self):
        text = post_story.relay_ini(port=40123, host="80.66.82.19", server_port=7030)
        cfg = configparser.ConfigParser()
        cfg.read_string(text)
        self.assertEqual(cfg["Bypass"]["listen_port"], "40123")
        self.assertEqual(cfg["Bypass"]["listen_host"], "127.0.0.1")
        self.assertEqual(cfg["BlackRussia"]["host"], "80.66.82.19")
        self.assertEqual(cfg["BlackRussia"]["port"], "7030")
        self.assertFalse(cfg.has_section("Proxy"))
        self.assertEqual(cfg["Auth"]["auth_auto"], "true")
        self.assertEqual(cfg["Auth"]["reg_auto"], "false")

    def test_relay_ini_with_proxy(self):
        proxy = {"host": "10.0.0.5", "port": 1080, "user": "u", "password": "p"}
        cfg = configparser.ConfigParser()
        cfg.read_string(post_story.relay_ini(port=40123, host="80.66.82.19", server_port=7030, proxy=proxy))
        self.assertEqual(cfg["Proxy"]["host"], "10.0.0.5")
        self.assertEqual(cfg["Proxy"]["port"], "1080")
        self.assertEqual(cfg["Proxy"]["user"], "u")

    def test_client_xml_substitutes_nick_and_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = post_story.client_xml(tmp, nick="Ivan_Petrov", port=40123)
            root = __import__("xml.etree.ElementTree", fromlist=["parse"]).parse(path).getroot()
        self.assertEqual(root.find("server").get("nickname"), "Ivan_Petrov")
        self.assertEqual(root.find("server").text, "127.0.0.1:40123")
        self.assertEqual(root.get("runmode"), "2")

    def test_relay_env_quest_mode_and_proxy_cleanup(self):
        base = {"RAWT_PROXY_HOST": "old", "RAWT_PROXY_REQUIRED": "0", "RAWT_BANK_DESTINATION": "x", "PATH": "/bin"}
        env = post_story.relay_env(nick="Ivan_Petrov", password="pw", proxy=None, base=base)
        self.assertEqual(env["BRBYPASS_NICKNAME"], "Ivan_Petrov")
        self.assertEqual(env["BRBYPASS_PASSWORD"], "pw")
        self.assertEqual(env["BRBYPASS_TUTORIAL"], "0")
        self.assertEqual(env["RAWT_QUEST_AUTO"], "1")
        self.assertEqual(env["RAWT_BANK_AUTO"], "1")
        self.assertNotIn("RAWT_PROXY_HOST", env)
        self.assertNotIn("RAWT_BANK_DESTINATION", env)
        self.assertEqual(env["PATH"], "/bin")

    def test_relay_env_with_proxy_sets_required_flag(self):
        proxy = {"host": "10.0.0.5", "port": 1080, "user": "u", "password": "p"}
        env = post_story.relay_env(nick="Ivan_Petrov", password="pw", proxy=proxy, base={})
        self.assertEqual(env["RAWT_PROXY_HOST"], "10.0.0.5")
        self.assertEqual(env["RAWT_PROXY_REQUIRED"], "1")

    def test_client_env_drops_proxy_credentials(self):
        env = {"RAWT_PROXY_HOST": "h", "RAWT_PROXY_USER": "u", "RAWT_PROXY_PASSWORD": "p"}
        self.assertEqual(post_story._client_env(env), {"RAWT_PROXY_HOST": "h"})


class TimeoutTests(unittest.TestCase):
    def test_timeout_env_is_bounded(self):
        with patch.dict(os.environ, {post_story.TIMEOUT_ENV: "5"}):
            self.assertEqual(post_story._timeout_sec(), 60)
        with patch.dict(os.environ, {post_story.TIMEOUT_ENV: "abc"}):
            self.assertEqual(post_story._timeout_sec(), post_story.DEFAULT_TIMEOUT_SEC)


class HookTests(unittest.TestCase):
    def test_worker_calls_post_story_after_verified_reward(self):
        source = Path(post_story.__file__).resolve().parents[1].joinpath("slava_worker.py").read_text(encoding="utf-8")
        self.assertIn("from slava.post_story import dyadya_slava_rek", source)
        reward = source.index("if archive and archive.verified_reward():")
        due = source.index("post_story_due = True", reward)
        final = source.index("    finally:\n        if bot is not None:", reward)
        call = source.index("dyadya_slava_rek(nick=account", final)
        self.assertLess(reward, due)
        self.assertLess(final, call)


if __name__ == "__main__":
    unittest.main()
