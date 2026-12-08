# -*- coding: utf-8 -*-
"""fetcher 侧出站接入的单元测试。

覆盖 :func:`libs.fetcher._set_pinned_addresses` 与 :func:`libs.fetcher._apply_resolve`：
``Decision.pinned`` 必须落成**一条** ``RESOLVE`` 条目、多地址用逗号分隔——这是
"校验了 A、却连到 B"的唯一防线，也是多 A 记录下不丢地址的前提。

最后一组用例建立真实的本地连接，验证多地址条目确实能回退到可用地址。
"""

import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from libs import fetcher as fetcher_mod  # noqa: E402
from libs import net_guard  # noqa: E402


class FakeCurl:
    def __init__(self):
        self.options = {}

    def setopt(self, key, value):
        self.options[key] = value


def resolve_entries(curl):
    return curl.options[fetcher_mod.pycurl.RESOLVE]


@unittest.skipIf(fetcher_mod.pycurl is None, "当前环境没有 pycurl")
class TestApplyResolve(unittest.TestCase):
    def test_ipv4_pinned_with_default_port(self):
        curl = FakeCurl()
        fetcher_mod._apply_resolve(curl, "https://example.com/", ("1.2.3.4",))
        self.assertEqual(resolve_entries(curl), ["example.com:443:1.2.3.4"])

    def test_multi_address_goes_into_single_entry(self):
        # libcurl 对同一 host:port 的后写条目会覆盖前一条，拆成多条只剩最后一个地址
        curl = FakeCurl()
        fetcher_mod._apply_resolve(
            curl, "http://example.com:8080/", ("1.2.3.4", "2606:4700::1111")
        )
        self.assertEqual(
            resolve_entries(curl), ["example.com:8080:1.2.3.4,[2606:4700::1111]"]
        )

    def test_legacy_libcurl_pins_ipv4_over_ipv6(self):
        # 旧版 libcurl 不支持条目内多地址：退化为单地址时不能钉到不可达的 IPv6
        curl = FakeCurl()
        with mock.patch.object(
            fetcher_mod, "_supports_multi_addr_resolve", return_value=False
        ), mock.patch.object(
            net_guard, "_routable", side_effect=lambda ip, port: ip == "1.2.3.4"
        ):
            fetcher_mod._apply_resolve(
                curl, "https://example.com/", ("2606:4700::1111", "1.2.3.4")
            )
        self.assertEqual(resolve_entries(curl), ["example.com:443:1.2.3.4"])

    def test_legacy_libcurl_keeps_ipv6_when_routable(self):
        curl = FakeCurl()
        with mock.patch.object(
            fetcher_mod, "_supports_multi_addr_resolve", return_value=False
        ), mock.patch.object(net_guard, "_routable", return_value=True):
            fetcher_mod._apply_resolve(
                curl, "https://example.com/", ("2606:4700::1111", "1.2.3.4")
            )
        self.assertEqual(resolve_entries(curl), ["example.com:443:[2606:4700::1111]"])

    def test_legacy_libcurl_falls_back_to_ipv6(self):
        curl = FakeCurl()
        with mock.patch.object(
            fetcher_mod, "_supports_multi_addr_resolve", return_value=False
        ), mock.patch.object(net_guard, "_routable", return_value=False):
            fetcher_mod._apply_resolve(
                curl, "https://example.com/", ("2606:4700::1111",)
            )
        self.assertEqual(resolve_entries(curl), ["example.com:443:[2606:4700::1111]"])

    def test_proxy_endpoint_pinning_uses_single_entry(self):
        curl = FakeCurl()
        fetcher_mod._set_pinned_addresses(
            curl, "proxy.example.com", 1080, ("2606:4700::1111", "1.2.3.4")
        )
        self.assertEqual(
            resolve_entries(curl), ["proxy.example.com:1080:[2606:4700::1111],1.2.3.4"]
        )

    def test_empty_pinned_is_noop(self):
        curl = FakeCurl()
        fetcher_mod._apply_resolve(curl, "https://example.com/", ())
        self.assertEqual(curl.options, {})

    def test_missing_host_is_noop_for_pinning(self):
        curl = FakeCurl()
        fetcher_mod._set_pinned_addresses(curl, "", 443, ("1.2.3.4",))
        self.assertEqual(curl.options, {})

    def test_bad_url_is_rejected(self):
        curl = FakeCurl()
        # 钉不住就必须让请求失败：静默降级等于把已校验的域名交回 curl 自行解析
        with self.assertRaises(net_guard.EgressDenied):
            fetcher_mod._apply_resolve(curl, "http://", ("1.2.3.4",))
        self.assertEqual(curl.options, {})

    def test_setopt_failure_is_not_swallowed(self):
        class BrokenCurl(FakeCurl):
            def setopt(self, key, value):
                raise OSError("setopt failed")

        with self.assertRaises(OSError):
            fetcher_mod._apply_resolve(
                BrokenCurl(), "https://example.com/", ("1.2.3.4",)
            )


class QuietHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server 约定
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):  # noqa: D102 - 静音访问日志
        pass


@unittest.skipIf(fetcher_mod.pycurl is None, "当前环境没有 pycurl")
class TestPinnedConnection(unittest.TestCase):
    """真实连接：条目内多地址必须能回退，条目拆成多条则只剩最后一个地址。

    ``::1`` 上不监听，连接会被立即拒绝，正好用来验证回退顺序无关性。
    """

    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), QuietHandler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def status_of(self, ips):
        pycurl = fetcher_mod.pycurl
        curl = pycurl.Curl()
        try:
            curl.setopt(pycurl.URL, f"http://pin.test:{self.port}/")
            curl.setopt(pycurl.WRITEFUNCTION, lambda data: None)
            curl.setopt(pycurl.PROXY, "")
            curl.setopt(pycurl.CONNECTTIMEOUT, 5)
            curl.setopt(pycurl.TIMEOUT, 10)
            fetcher_mod._set_pinned_addresses(curl, "pin.test", self.port, ips)
            curl.perform()
            return curl.getinfo(pycurl.RESPONSE_CODE)
        finally:
            curl.close()

    def test_unreachable_ipv6_falls_back_to_ipv4(self):
        self.assertEqual(self.status_of(("::1", "127.0.0.1")), 200)

    def test_order_does_not_matter(self):
        self.assertEqual(self.status_of(("127.0.0.1", "::1")), 200)


if __name__ == "__main__":
    unittest.main()
