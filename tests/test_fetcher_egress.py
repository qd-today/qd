# -*- coding: utf-8 -*-
"""fetcher 侧出站接入的单元测试（不联网）。

目前覆盖 :func:`libs.fetcher._apply_resolve`：确认 ``Decision.pinned`` 被正确转换成
curl 的 ``RESOLVE`` 条目——这是"校验了 A、却连到 B"的唯一防线。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from libs import fetcher as fetcher_mod  # noqa: E402
from libs import net_guard  # noqa: E402


class FakeCurl:
    def __init__(self):
        self.options = {}

    def setopt(self, key, value):
        self.options[key] = value


@unittest.skipIf(fetcher_mod.pycurl is None, "当前环境没有 pycurl")
class TestApplyResolve(unittest.TestCase):
    def test_ipv4_pinned_with_default_port(self):
        curl = FakeCurl()
        fetcher_mod._apply_resolve(curl, "https://example.com/", ("1.2.3.4",))
        self.assertEqual(
            curl.options[fetcher_mod.pycurl.RESOLVE], ["example.com:443:1.2.3.4"]
        )

    def test_explicit_port_and_ipv6_brackets(self):
        curl = FakeCurl()
        fetcher_mod._apply_resolve(
            curl, "http://example.com:8080/", ("2606:4700::1111", "1.2.3.4")
        )
        self.assertEqual(
            curl.options[fetcher_mod.pycurl.RESOLVE],
            ["example.com:8080:[2606:4700::1111]", "example.com:8080:1.2.3.4"],
        )

    def test_empty_pinned_is_noop(self):
        curl = FakeCurl()
        fetcher_mod._apply_resolve(curl, "https://example.com/", ())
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


if __name__ == "__main__":
    unittest.main()
