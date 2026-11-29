# -*- coding: utf-8 -*-
"""代理上下文、共享守卫与 aiohttp 接入的回归测试。"""

import os
import socket
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from libs import egress_http, net_guard as ng  # noqa: E402


class FakeResolver:
    def __init__(self, mapping=None):
        self.mapping = mapping or {}

    async def resolve(self, host, port, family=0):
        if host not in self.mapping:
            raise OSError(f"cannot resolve {host}")
        return [(socket.AF_INET, (ip, port)) for ip in self.mapping[host]]


def make_guard(**kwargs):
    kwargs.setdefault("resolver", FakeResolver({"proxy.example.com": ["8.8.8.8"]}))
    kwargs.setdefault("self_port", 8923)
    return ng.EgressGuard(**kwargs)


class TestParseProxy(unittest.TestCase):
    def test_dict_form(self):
        info = ng.parse_proxy({"scheme": "socks5", "host": "127.0.0.1", "port": 7890})
        self.assertEqual(info.scheme, "socks5")
        self.assertEqual(info.port, 7890)
        self.assertEqual(info.dns, "local")

    def test_url_form_and_default_port(self):
        info = ng.parse_proxy("http://proxy.example.com")
        self.assertEqual(info.host, "proxy.example.com")
        self.assertEqual(info.port, 80)
        self.assertEqual(info.dns, "remote")

    def test_remote_dns_schemes(self):
        for scheme in ("http", "https", "socks5h"):
            with self.subTest(scheme=scheme):
                self.assertEqual(
                    ng.parse_proxy(f"{scheme}://proxy.example.com:1080").dns, "remote"
                )
        self.assertEqual(ng.parse_proxy("socks5://proxy.example.com:1080").dns, "local")

    def test_rejects_unknown_scheme_and_unsafe_host(self):
        self.assertIsNone(ng.parse_proxy({"scheme": "gopher", "host": "8.8.8.8", "port": 80}))
        self.assertIsNone(ng.parse_proxy("http://a%2fb.example.com"))
        self.assertIsNone(ng.parse_proxy(""))


class TestProxyCheck(unittest.IsolatedAsyncioTestCase):
    async def test_anon_never_allowed_to_use_proxy(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check(
                "http://1.1.1.1/", subject="anon",
                proxy={"scheme": "http", "host": "8.8.8.8", "port": 8080},
            )

    async def test_user_private_proxy_denied(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check(
                "http://1.1.1.1/", subject="user",
                proxy={"scheme": "http", "host": "127.0.0.1", "port": 6379},
            )

    async def test_admin_private_proxy_allowed(self):
        guard = make_guard()
        decision = await guard.check(
            "http://1.1.1.1/", subject="admin",
            proxy={"scheme": "socks5", "host": "127.0.0.1", "port": 7890},
        )
        self.assertEqual(decision.proxy_pinned, ("127.0.0.1",))
        self.assertEqual(decision.proxy_dns, "local")

    async def test_metadata_proxy_denied_even_for_admin(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check(
                "http://1.1.1.1/", subject="admin",
                proxy={"scheme": "http", "host": "169.254.169.254", "port": 80},
            )

    async def test_remote_dns_is_recorded(self):
        guard = make_guard()
        decision = await guard.check(
            "http://1.1.1.1/", subject="user",
            proxy="socks5h://proxy.example.com:1080",
        )
        self.assertEqual(decision.proxy_dns, "remote")
        self.assertEqual(decision.proxy_pinned, ("8.8.8.8",))

    async def test_remote_dns_can_be_disabled(self):
        guard = make_guard(allow_remote_dns_proxy=False)
        with self.assertRaises(ng.EgressDenied):
            await guard.check(
                "http://1.1.1.1/", subject="user",
                proxy="socks5h://proxy.example.com:1080",
            )

    async def test_allow_proxy_for_none(self):
        guard = make_guard(allow_proxy_for="none")
        with self.assertRaises(ng.EgressDenied):
            await guard.check(
                "http://1.1.1.1/", subject="admin",
                proxy={"scheme": "socks5", "host": "8.8.8.8", "port": 1080},
            )

    async def test_invalid_proxy_spec_is_denied(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check(
                "http://1.1.1.1/", subject="user",
                proxy={"scheme": "ftp", "host": "8.8.8.8", "port": 21},
            )


class TestSharedGuard(unittest.TestCase):
    def tearDown(self):
        ng.set_guard(None)

    def test_get_guard_is_cached_and_replaces(self):
        first = ng.get_guard()
        self.assertIs(first, ng.get_guard())
        injected = make_guard()
        ng.set_guard(injected)
        self.assertIs(ng.get_guard(), injected)


class TestPinnedResolver(unittest.IsolatedAsyncioTestCase):
    async def test_returns_only_pinned_addresses(self):
        resolver = egress_http.PinnedResolver(("1.2.3.4", "2606:4700::1111"))
        out = await resolver.resolve("example.com", 443, socket.AF_UNSPEC)
        self.assertEqual([item["host"] for item in out], ["1.2.3.4", "2606:4700::1111"])
        self.assertTrue(all(item["hostname"] == "example.com" for item in out))
        self.assertEqual({item["family"] for item in out},
                         {socket.AF_INET, socket.AF_INET6})

    async def test_family_is_honoured(self):
        resolver = egress_http.PinnedResolver(("1.2.3.4", "2606:4700::1111"))
        out = await resolver.resolve("example.com", 443, socket.AF_INET)
        self.assertEqual([item["host"] for item in out], ["1.2.3.4"])

    async def test_no_pinned_addresses(self):
        self.assertEqual(await egress_http.PinnedResolver(()).resolve("x", 80), [])


class TestGuardedSession(unittest.IsolatedAsyncioTestCase):
    async def test_pinned_injects_connector(self):
        decision = ng.Decision(pinned=("1.2.3.4",))
        async with egress_http.session(decision) as session:
            self.assertIsInstance(
                session.connector._resolver, egress_http.PinnedResolver
            )

    async def test_remote_dns_skips_connector(self):
        decision = ng.Decision(pinned=("1.2.3.4",), proxy_dns="remote")
        async with egress_http.session(decision) as session:
            self.assertNotIsInstance(
                session.connector._resolver, egress_http.PinnedResolver
            )


if __name__ == "__main__":
    unittest.main()
