"""Admission control: API keys, CORS origins, rate/concurrency caps."""

import unittest

from converter_engine.limits import (
    AdmissionControl,
    api_key_valid,
    configured_api_keys,
    cors_origin_allowed,
)


class ApiKeyTest(unittest.TestCase):
    def test_no_keys_means_auth_off(self):
        self.assertTrue(api_key_valid("", []))
        self.assertTrue(api_key_valid("anything", []))

    def test_single_and_rotated_keys(self):
        keys = configured_api_keys(
            {"API_KEY": "main", "API_KEYS": "ui-key, backup ,main"})
        self.assertEqual(keys, ["main", "ui-key", "backup"])
        self.assertTrue(api_key_valid("ui-key", keys))
        self.assertFalse(api_key_valid("wrong", keys))
        self.assertFalse(api_key_valid("", keys))


class CorsTest(unittest.TestCase):
    def test_exact_star_and_wildcard_subdomain(self):
        allowed = ["https://*.sbmedia.my.id", "https://sbmedia.my.id"]
        self.assertTrue(cors_origin_allowed(
            "https://converter.sbmedia.my.id", allowed))
        self.assertTrue(cors_origin_allowed("https://sbmedia.my.id", allowed))
        self.assertFalse(cors_origin_allowed(
            "https://a.b.sbmedia.my.id", allowed))
        self.assertFalse(cors_origin_allowed(
            "https://evil-sbmedia.my.id", allowed))
        self.assertFalse(cors_origin_allowed(
            "http://converter.sbmedia.my.id", allowed))
        self.assertFalse(cors_origin_allowed("", allowed))
        self.assertTrue(cors_origin_allowed("https://any.example", ["*"]))


class AdmissionTest(unittest.TestCase):
    def test_rate_limit_window(self):
        control = AdmissionControl(rate_per_minute=3,
                                   max_concurrent_per_ip=0,
                                   max_inflight_jobs=0)
        for i in range(3):
            ok, _, _ = control.reserve("1.2.3.4", 0, now=1000 + i)
            self.assertTrue(ok)
            control.release("1.2.3.4")
        ok, reason, retry = control.reserve("1.2.3.4", 0, now=1003)
        self.assertFalse(ok)
        self.assertIn("rate limit", reason)
        self.assertGreaterEqual(retry, 1)
        # a different client is unaffected, and the window slides
        self.assertTrue(control.reserve("5.6.7.8", 0, now=1003)[0])
        self.assertTrue(control.reserve("1.2.3.4", 0, now=1061)[0])

    def test_per_ip_concurrency(self):
        control = AdmissionControl(rate_per_minute=0,
                                   max_concurrent_per_ip=2,
                                   max_inflight_jobs=0)
        self.assertTrue(control.reserve("1.2.3.4", 0)[0])
        self.assertTrue(control.reserve("1.2.3.4", 0)[0])
        ok, reason, _ = control.reserve("1.2.3.4", 0)
        self.assertFalse(ok)
        self.assertIn("concurrent", reason)
        control.release("1.2.3.4")
        self.assertTrue(control.reserve("1.2.3.4", 0)[0])

    def test_global_inflight_cap(self):
        control = AdmissionControl(rate_per_minute=0,
                                   max_concurrent_per_ip=0,
                                   max_inflight_jobs=10)
        self.assertTrue(control.reserve("1.2.3.4", 9)[0])
        ok, reason, retry = control.reserve("1.2.3.4", 10)
        self.assertFalse(ok)
        self.assertIn("queue is full", reason)
        self.assertGreater(retry, 0)

    def test_zero_disables_everything(self):
        control = AdmissionControl(0, 0, 0)
        for _ in range(50):
            self.assertTrue(control.reserve("1.2.3.4", 9999)[0])


if __name__ == "__main__":
    unittest.main()


class PublicKeyTest(unittest.TestCase):
    def test_public_keys_parsed_separately(self):
        from converter_engine.limits import configured_public_api_keys
        keys = configured_public_api_keys(
            {"PUBLIC_API_KEYS": "web-1, web-2 ,web-1"})
        self.assertEqual(keys, ["web-1", "web-2"])
