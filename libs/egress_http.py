# -*- coding: utf-8 -*-
"""aiohttp 出站接入：统一策略判定 + 连接锁定。

``net_guard`` 保持与传输层无关；本模块把 ``Decision`` 落到 aiohttp 官方的
``AbstractResolver`` 扩展点上，避免"校验了 A、却连到 B"。Tornado 侧已有
``hostname_mapping``，aiohttp 没有等价能力，因此这里使用官方 resolver 接口。
"""

import socket

import aiohttp

from libs import net_guard

__all__ = ["PinnedResolver", "check", "session"]


class PinnedResolver(aiohttp.abc.AbstractResolver):
    """只返回已通过策略判定的地址，不再做第二次 DNS 解析。"""

    def __init__(self, ips):
        self._ips = tuple(ips)

    async def resolve(self, host, port=0, family=socket.AF_INET):
        resolved = []
        for ip in self._ips:
            addr_family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            if family and family != addr_family:
                continue
            resolved.append(
                {
                    "hostname": host,
                    "host": ip,
                    "port": port,
                    "family": addr_family,
                    "proto": 0,
                    "flags": socket.AI_NUMERICHOST,
                }
            )
        return resolved

    async def close(self):
        return None


async def check(url, *, subject="anon", method="GET", proxy=None, anchors=None):
    """复用共享守卫判定一次出站。"""

    return await net_guard.get_guard().check(
        url, subject=subject, method=method, proxy=proxy, anchors=anchors
    )


def session(decision, **kwargs):
    """按判定结果构造 ``ClientSession``；有 pinned 时锁定连接 IP。

    ``proxy_dns=remote`` 时目标域名由代理侧解析，本地 pin 不生效，此时
    不注入 connector，只保留目标地址判定（与设计文档的责任边界一致）。
    """

    if decision.pinned and decision.proxy_dns != "remote":
        kwargs["connector"] = aiohttp.TCPConnector(
            resolver=PinnedResolver(decision.pinned)
        )
    return aiohttp.ClientSession(**kwargs)
