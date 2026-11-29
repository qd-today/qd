# -*- coding: utf-8 -*-
"""``libs.utils.is_ip`` 迁移到 :mod:`ipaddress` 后的行为回归。

调用方是 ``ip2varbinary(remote_ip, is_ip(remote_ip))``（入库格式），
因此同时验证判定结果与打包结果，避免"判成 6 却 inet_pton 失败"。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from libs import utils  # noqa: E402


class TestIsIp(unittest.TestCase):
    def test_ipv4(self):
        self.assertEqual(utils.is_ip("1.2.3.4"), 4)
        self.assertEqual(utils.is_ip("255.255.255.255"), 4)

    def test_ipv6(self):
        for addr in ("::1", "2001:db8::1", "::ffff:127.0.0.1", "fe80::1"):
            with self.subTest(addr=addr):
                self.assertEqual(utils.is_ip(addr), 6)

    def test_non_ip(self):
        for addr in ("", None, "example.com", "127.1", "2130706433",
                     "999.1.1.1", b"1.2.3.4"):
            with self.subTest(addr=addr):
                self.assertEqual(utils.is_ip(addr), 0)

    def test_scoped_ipv6_is_rejected(self):
        # 原实现的 zone 规则被注释掉，inet_pton 同样不接受 scope id
        self.assertEqual(utils.is_ip("fe80::1%eth0"), 0)

    def test_ip2varbinary_accepts_all_recognized_addresses(self):
        for addr in ("1.2.3.4", "::1", "::ffff:127.0.0.1"):
            with self.subTest(addr=addr):
                version = utils.is_ip(addr)
                packed = utils.ip2varbinary(addr, version)
                self.assertIsNotNone(packed)
                self.assertEqual(len(packed), 4 if version == 4 else 16)


if __name__ == "__main__":
    unittest.main()
