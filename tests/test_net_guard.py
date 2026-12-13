# -*- coding: utf-8 -*-
"""``libs.net_guard`` 的策略回归测试。

关注两类问题：

1. IP 判定的边界（组播、CGNAT、IPv4-mapped、6to4、Teredo、NAT64、十进制字面量）；
2. 主体等级与白名单的组合语义——尤其是"默认只给 admin 放私网"这条。

运行: python -m unittest tests.test_net_guard -v
"""

import asyncio
import ipaddress
import os
import socket
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from libs import net_guard as ng  # noqa: E402


class FakeResolver:
    """按 host 返回固定地址；未登记的主机视为解析失败。"""

    def __init__(self, mapping):
        self.mapping = mapping

    async def resolve(self, host, port, family=0):
        if host not in self.mapping:
            raise OSError(f"cannot resolve {host}")
        return [(socket.AF_INET, (ip, port)) for ip in self.mapping[host]]


PUBLIC = "93.184.216.34"

DEFAULT_MAP = {
    "example.com": [PUBLIC],
    "dual.test": [PUBLIC, "10.0.0.1"],
    "rebind.test": [PUBLIC, "127.0.0.1"],
    "2130706433": ["127.0.0.1"],  # 模拟 getaddrinfo 对十进制 IP 的处理
    "metadata.test": ["169.254.169.254"],
    "idp.internal": ["10.0.0.1"],
    "other.internal": ["10.0.0.2"],
    # 与 idp.internal 同端口、可解析的"后缀相似"主机：用来证伪「锚点按后缀匹配」
    # 的实现。必须能在 FakeResolver 里解析成功，否则拒绝原因是解析失败而非策略，
    # 测试会变成 vacuous pass（实测踩过）。
    "evil.idp.internal": ["10.0.0.3"],
}


def make_guard(**kwargs):
    kwargs.setdefault("self_hosts", ("localhost", "127.0.0.1"))
    kwargs.setdefault("self_port", 80)
    kwargs.setdefault("resolver", FakeResolver(DEFAULT_MAP))
    return ng.EgressGuard(**kwargs)


class TestIsPublicIp(unittest.TestCase):
    def test_private_and_special_are_blocked(self):
        for ip in (
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "127.0.0.1",
            "0.0.0.0",
            "169.254.169.254",
            "100.100.100.200",
            "100.64.0.1",
            "::1",
            "fc00::1",
            "fe80::1",
            "2001:db8::1",
            "::ffff:127.0.0.1",
            "2002:7f00:1::1",  # 6to4 内嵌 127.0.0.1
            "64:ff9b::7f00:1",  # NAT64 内嵌 127.0.0.1
        ):
            with self.subTest(ip=ip):
                self.assertFalse(ng.is_public_ip(ip), ip)

    def test_multicast_is_blocked_despite_is_global(self):
        # 224.0.0.1 的 is_global 在 CPython 3.13/3.14 都是 True，必须靠 is_multicast 拦
        self.assertTrue(ipaddress.ip_address("224.0.0.1").is_global)
        self.assertFalse(ng.is_public_ip("224.0.0.1"))
        self.assertFalse(ng.is_public_ip("ff02::1"))

    def test_public_addresses_pass(self):
        for ip in ("8.8.8.8", "1.1.1.1", "2606:4700::1111", "::ffff:8.8.8.8"):
            with self.subTest(ip=ip):
                self.assertTrue(ng.is_public_ip(ip), ip)

    def test_metadata_detection(self):
        self.assertTrue(ng.is_metadata_ip("169.254.169.254"))
        self.assertTrue(ng.is_metadata_ip("100.100.100.200"))
        self.assertFalse(ng.is_metadata_ip("8.8.8.8"))


class CountingResolver(FakeResolver):
    """记录调用次数，用于验证 DNS 缓存生效。"""

    def __init__(self, mapping):
        super().__init__(mapping)
        self.calls = 0

    async def resolve(self, host, port, family=0):
        self.calls += 1
        return await super().resolve(host, port, family)


class TestAllowListParse(unittest.TestCase):
    def test_parse_forms(self):
        entries = ng.parse_allow_list(
            "192.168.1.0/24,10.0.0.5:8080,[fd00::1]:443,1.2.3.4,fd00::2"
        )
        self.assertEqual(len(entries), 5)
        self.assertIsNone(entries[0].port)
        self.assertEqual(entries[1].port, 8080)
        self.assertEqual(entries[2].port, 443)
        self.assertEqual(str(entries[2].network), "fd00::1/128")
        # 裸 IPv6（无方括号）也要能解析
        self.assertEqual(str(entries[4].network), "fd00::2/128")
        self.assertIsNone(entries[4].port)

    def test_invalid_entries_are_skipped(self):
        self.assertEqual(ng.parse_allow_list("not-an-ip,"), ())


class TestGuard(unittest.IsolatedAsyncioTestCase):
    async def test_anon_public_allowed_and_pinned(self):
        guard = make_guard()
        decision = await guard.check("https://example.com/x", subject="anon")
        self.assertFalse(decision.internal)
        self.assertEqual(decision.pinned, (PUBLIC,))

    async def test_anon_private_literal_denied(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://10.0.0.1/", subject="anon")

    async def test_admin_private_allowed_by_default(self):
        guard = make_guard()
        decision = await guard.check("http://10.0.0.1/", subject="admin")
        self.assertEqual(decision.pinned, ("10.0.0.1",))

    async def test_user_private_denied_by_default(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://10.0.0.1/", subject="user")

    async def test_user_private_allowed_when_configured(self):
        guard = make_guard(allow_private_for="user")
        decision = await guard.check("http://10.0.0.1/", subject="user")
        self.assertEqual(decision.pinned, ("10.0.0.1",))

    async def test_allowlist_matches_ip_and_port(self):
        # 白名单的作用是"给默认不能碰私网的主体开口子"，所以用 user + allow_for=user 验证；
        # admin 本来就允许全部私网（见下一个用例），在白名单上测不出端口差异。
        guard = make_guard(allow="10.0.0.5:8080", allow_for="user")
        decision = await guard.check("http://10.0.0.5:8080/x", subject="user")
        self.assertEqual(decision.pinned, ("10.0.0.5",))
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://10.0.0.5:8081/x", subject="user")

    async def test_admin_private_does_not_need_allowlist(self):
        # 记录一个容易被误解的语义：allow_private_for=admin 时，admin 对私网是"全放"，
        # 白名单对 admin 不产生额外限制，因此默认 allow_for=admin 实际是冗余的。
        guard = make_guard(allow="10.0.0.5:8080", allow_for="admin")
        decision = await guard.check("http://10.0.0.5:9999/", subject="admin")
        self.assertEqual(decision.pinned, ("10.0.0.5",))

    async def test_allowlist_not_applied_to_lower_subject(self):
        guard = make_guard(allow="10.0.0.5:8080", allow_for="admin")
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://10.0.0.5:8080/x", subject="anon")

    async def test_metadata_denied_even_for_admin(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://169.254.169.254/latest/meta-data/", subject="admin")

    async def test_metadata_can_be_enabled_explicitly(self):
        guard = make_guard(allow_metadata=True)
        decision = await guard.check("http://169.254.169.254/", subject="admin")
        self.assertEqual(decision.pinned, ("169.254.169.254",))

    async def test_all_resolved_addresses_must_pass(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://dual.test/", subject="anon")

    async def test_rebinding_domain_denied(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://rebind.test/", subject="anon")

    async def test_decimal_ip_is_resolved_then_denied(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://2130706433/", subject="anon")

    async def test_userinfo_rejected(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://user:pass@example.com/", subject="admin")

    async def test_unsupported_scheme_rejected(self):
        guard = make_guard()
        for url in ("file:///etc/passwd", "gopher://example.com/", "ftp://example.com/"):
            with self.subTest(url=url), self.assertRaises(ng.EgressDenied):
                await guard.check(url, subject="admin")

    async def test_api_scheme_only_util(self):
        guard = make_guard()
        decision = await guard.check("api://util/unicode?content=x", subject="anon")
        self.assertTrue(decision.internal)
        self.assertEqual(decision.rewritten_url, "http://localhost:80/util/unicode?content=x")
        with self.assertRaises(ng.EgressDenied):
            await guard.check("api://tpls/public", subject="anon")

    async def test_api_scheme_allows_post_only(self):
        guard = make_guard()
        await guard.check("api://util/string/replace", subject="anon", method="POST")
        with self.assertRaises(ng.EgressDenied):
            await guard.check("api://util/rsa", subject="anon", method="PUT")

    async def test_self_origin_util_is_internal(self):
        guard = make_guard()
        decision = await guard.check("http://127.0.0.1:80/util/timestamp", subject="anon")
        self.assertTrue(decision.internal)
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://127.0.0.1:80/my/", subject="anon")

    async def test_log_mode_does_not_raise(self):
        guard = make_guard(mode="log")
        decision = await guard.check("http://10.0.0.1/", subject="anon")
        self.assertFalse(decision.internal)
        self.assertEqual(decision.pinned, ())

    async def test_unsafe_host_rejected(self):
        # 解析器差异类：反斜杠、百分号、非 ASCII 域名
        guard = make_guard()
        for url in (
            "http://example.com\\evil.test/",
            "http://a%2fb.com/",
            "http://\uff11\uff12\uff17.0.0.1/",
        ):
            with self.subTest(url=url), self.assertRaises(ng.EgressDenied):
                await guard.check(url, subject="admin")

    async def test_dns_result_is_cached(self):
        resolver = CountingResolver(DEFAULT_MAP)
        guard = make_guard(resolver=resolver)
        await guard.check("https://example.com/a", subject="anon")
        await guard.check("https://example.com/b", subject="anon")
        self.assertEqual(resolver.calls, 1)

    async def test_dns_cache_expires(self):
        resolver = CountingResolver(DEFAULT_MAP)
        guard = make_guard(resolver=resolver, dns_cache_ttl=0.01)
        await guard.check("https://example.com/a", subject="anon")
        await asyncio.sleep(0.02)
        await guard.check("https://example.com/b", subject="anon")
        self.assertEqual(resolver.calls, 2)

    async def test_default_port_is_normalized(self):
        guard = make_guard(allow="93.184.216.34:443", allow_for="admin")
        # https 未写端口时按 443 处理，才能命中白名单
        decision = await guard.check("https://example.com/", subject="admin")
        self.assertEqual(decision.pinned, (PUBLIC,))

    async def test_api_scheme_path_traversal_denied(self):
        guard = make_guard()
        for url in (
            "api://util/../tpls/public",
            "api://util/../../my/",
            "api://util/..%2ftpls/public",
            "api://util/%2e%2e/tpls/public",
        ):
            with self.subTest(url=url), self.assertRaises(ng.EgressDenied):
                await guard.check(url, subject="anon")

    async def test_self_origin_path_traversal_denied(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://127.0.0.1:80/util/../my/", subject="anon")

    async def test_self_origin_without_port_is_rewritten(self):
        guard = make_guard(self_port=8923)
        decision = await guard.check(
            "http://localhost/util/timestamp?x=1", subject="anon"
        )
        self.assertTrue(decision.internal)
        self.assertEqual(
            decision.rewritten_url, "http://localhost:8923/util/timestamp?x=1"
        )

    async def test_metadata_ipv6_denied_for_admin(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check(
                "http://[fd00:ec2::254]/latest/meta-data/", subject="admin"
            )

    async def test_dns_failure_is_negative_cached(self):
        resolver = CountingResolver({})
        guard = make_guard(resolver=resolver)
        for _ in range(3):
            with self.assertRaises(ng.EgressDenied):
                await guard.check("https://missing.test/", subject="anon")
        self.assertEqual(resolver.calls, 1)


class TestEgressAnchors(unittest.IsolatedAsyncioTestCase):
    """``anchors`` 定向放行：只对完全相同的 host:port 生效，不覆盖元数据。

    这是给「服务端静态配置的内网上游」开的口子（OIDC 的 issuer），因此负例比
    正例更重要：网段/后缀匹配、端口不一致、云元数据地址都必须仍然被拒。
    """

    async def test_anchor_allows_private_target_for_anon(self):
        guard = make_guard()
        decision = await guard.check(
            "http://idp.internal:8080/realms/x",
            subject="anon",
            anchors=(("idp.internal", 8080),),
        )
        self.assertEqual(decision.pinned, ("10.0.0.1",))

    async def test_anchor_does_not_apply_without_it(self):
        # 对照组：同一目标不给锚点，anon 仍然被拒（证明放行来自锚点本身）
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://idp.internal:8080/realms/x", subject="anon")

    async def test_anchor_is_exact_host_not_suffix(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check(
                "http://evil.idp.internal:8080/",
                subject="anon",
                anchors=(("idp.internal", 8080),),
            )

    async def test_anchor_requires_matching_port(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check(
                "http://idp.internal:9999/",
                subject="anon",
                anchors=(("idp.internal", 8080),),
            )

    async def test_anchor_does_not_unlock_same_network(self):
        # 锚点不是"放行该网段"：同网段的另一台主机仍然被拒
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check(
                "http://other.internal:8080/",
                subject="anon",
                anchors=(("idp.internal", 8080),),
            )

    async def test_anchor_cannot_override_metadata(self):
        # 元数据判定在锚点之前，且不看 anchored 标志
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check(
                "http://169.254.169.254/latest/meta-data/",
                subject="anon",
                anchors=(("169.254.169.254", 80),),
            )

    async def test_anchor_matches_literal_ip_target(self):
        guard = make_guard()
        decision = await guard.check(
            "http://10.0.0.7:8080/",
            subject="anon",
            anchors=(("10.0.0.7", 8080),),
        )
        self.assertEqual(decision.pinned, ("10.0.0.7",))

    async def test_empty_anchors_behaves_like_none(self):
        guard = make_guard()
        with self.assertRaises(ng.EgressDenied):
            await guard.check("http://10.0.0.1/", subject="anon", anchors=())

    async def test_anchor_host_case_insensitive(self):
        guard = make_guard()
        decision = await guard.check(
            "http://IDP.INTERNAL:8080/realms/x",
            subject="anon",
            anchors=(("idp.internal", 8080),),
        )
        self.assertEqual(decision.pinned, ("10.0.0.1",))

    async def test_anchor_does_not_relax_public_targets(self):
        # 公网目标本来就允许，锚点不应改变其判定结果
        guard = make_guard()
        decision = await guard.check(
            "https://example.com/x",
            subject="anon",
            anchors=(("idp.internal", 8080),),
        )
        self.assertEqual(decision.pinned, (PUBLIC,))


class TestUtilPath(unittest.TestCase):
    def test_normal_forms_pass(self):
        for path in ("util", "util/unicode", "/util/delay/3", "/util/toolbox/notepad"):
            with self.subTest(path=path):
                self.assertTrue(ng.is_util_path(path))

    def test_traversal_forms_denied(self):
        for path in (
            "util/../tpls/public",
            "/util/../../my/",
            "util/..%2ftpls/public",
            "/util/%2e%2e/tpls/public",
            "tpls/public",
        ):
            with self.subTest(path=path):
                self.assertFalse(ng.is_util_path(path))


class TestPreferredSingle(unittest.TestCase):
    def test_picks_first_routable(self):
        # 双栈目标、本机无 IPv6 路由：跳过 IPv6 取 IPv4
        self.assertEqual(
            ng.preferred_single(
                ("2606:4700::1111", "1.2.3.4"),
                443,
                routable=lambda ip, port: ip == "1.2.3.4",
            ),
            "1.2.3.4",
        )

    def test_keeps_system_order_when_routable(self):
        self.assertEqual(
            ng.preferred_single(
                ("2606:4700::1111", "1.2.3.4"), 443, routable=lambda ip, port: True
            ),
            "2606:4700::1111",
        )

    def test_ipv6_only_is_untouched(self):
        # IPv6 单栈：候选里只有 IPv6，探测失败也不能返回空
        self.assertEqual(
            ng.preferred_single(
                ("2606:4700::1111",), 443, routable=lambda ip, port: False
            ),
            "2606:4700::1111",
        )

    def test_nothing_routable_returns_first_candidate(self):
        self.assertEqual(
            ng.preferred_single(
                ("2606:4700::1111", "1.2.3.4"), 443, routable=lambda ip, port: False
            ),
            "2606:4700::1111",
        )

    def test_probe_receives_target_port(self):
        seen = []

        def routable(ip, port):
            seen.append(port)
            return True

        ng.preferred_single(("1.2.3.4",), 8443, routable=routable)
        self.assertEqual(seen, [8443])

    def test_empty_returns_empty_string(self):
        self.assertEqual(ng.preferred_single((), 443), "")


class TestPinnedHostnameMapping(unittest.TestCase):
    def test_external_request_is_pinned_to_first_address(self):
        decision = ng.Decision(pinned=("1.2.3.4", "1.2.3.5"))
        self.assertEqual(
            ng.pinned_hostname_mapping("https://example.com/x", decision),
            {"example.com": "1.2.3.4"},
        )

    def test_pair_without_ipv6_route_prefers_ipv4(self):
        decision = ng.Decision(pinned=("2606:4700::1111", "1.2.3.4"))
        with mock.patch.object(
            ng, "_routable", side_effect=lambda ip, port: ip == "1.2.3.4"
        ):
            self.assertEqual(
                ng.pinned_hostname_mapping("https://example.com/", decision),
                {"example.com": "1.2.3.4"},
            )

    def test_pair_with_ipv6_route_keeps_order(self):
        decision = ng.Decision(pinned=("2606:4700::1111", "1.2.3.4"))
        with mock.patch.object(ng, "_routable", return_value=True):
            self.assertEqual(
                ng.pinned_hostname_mapping("https://example.com/", decision),
                {"example.com": "2606:4700::1111"},
            )

    def test_internal_and_unpinned_return_none(self):
        self.assertIsNone(
            ng.pinned_hostname_mapping(
                "http://localhost/util/x", ng.Decision(internal=True)
            )
        )
        self.assertIsNone(
            ng.pinned_hostname_mapping("https://example.com/", ng.Decision())
        )


if __name__ == "__main__":
    unittest.main()
