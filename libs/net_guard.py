# -*- coding: utf-8 -*-
"""出站访问策略（Egress Guard）。

本模块只负责回答一个问题：**某个主体，能否访问某个 URL；如果能，应该连到哪个 IP。**

设计要点：

1. 判定基于**解析后的 IP**，并把结果作为 ``Decision.pinned`` 返回，供调用方把连接
   锁定到这些地址（防 DNS rebinding）。只校验域名不锁定 IP 等于没校验。
2. ``api://`` 与"本站 + /util/ 前缀"属于内部通道，不参与 IP 判定，但路径被白名单
   到 ``/util/``，避免它变成"遍历自身全部路由"的后门。
3. 云元数据地址对**任何主体**默认拒绝，且白名单不能覆盖（避免误配把凭证送出去）。
4. 本模块不导入 ``config``；DNS 解析通过可注入的 resolver 完成，便于单测与复用。
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import posixpath
import socket
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Callable, Iterable, Sequence
from urllib.parse import unquote, urlsplit

from cachetools import TTLCache
from yarl import URL

logger = logging.getLogger("QD.Security")

# 对前端/调用方统一展示的拒绝文案：不区分"解析失败"与"策略拒绝"，
# 否则会留下"某内网域名是否存在"的探测 oracle。
MSG_DENIED = "目标地址不在允许的访问范围内"

# 主体等级 -> 允许私网所需的最低配置等级
_SUBJECT_RANK = {"anon": 3, "user": 2, "admin": 1}
_ALLOW_RANK = {"none": 0, "admin": 1, "user": 2, "all": 3}

# 云元数据：任何主体默认拒绝，白名单不覆盖
# 常见 fake-IP 网段（Clash/Surge 等透明代理的 DNS 会把所有域名解析到这里）。
# 命中时 IP 判定已经失真，公网域名会被当成私网拒绝——给出可操作的告警。
FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_fake_ip_warned = False

# 云元数据：任何主体默认拒绝，白名单与 allow_private_for 都不能覆盖。
# 覆盖链路本地整个 /16（AWS/GCP/Azure/阿里云 IMDS、ECS 任务元数据），
# 以及 AWS IMDSv2 的 IPv6 端点——它属于 ULA，否则会被 admin 的私网放行规则漏掉。
METADATA_NETS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "169.254.0.0/16",
        "100.100.100.200/32",
        "fd00:ec2::254/128",
    )
)


class EgressDenied(Exception):
    """目标被策略拒绝。消息可安全地展示给调用方。"""

    def __init__(self, message: str = MSG_DENIED):
        super().__init__(message)


def is_util_path(path: str) -> bool:
    """渲染后的路径是否落在 /util/ 下。

    先解码再归一化，避免 ``..`` / ``%2e%2e`` 绕过字符串前缀判断。
    内部通道是唯一跳过 IP 判定的路径，前缀判断必须按最终路径做。
    """

    normalized = posixpath.normpath("/" + unquote(path).lstrip("/"))
    return normalized == "/util" or normalized.startswith("/util/")


@dataclass(frozen=True)
class Decision:
    """一次出站判定的结果。"""

    internal: bool = False
    pinned: tuple[str, ...] = ()
    rewritten_url: str | None = None
    reason: str = ""
    proxy_pinned: tuple[str, ...] = ()
    proxy_dns: str = ""  # "" | "local" | "remote"


@dataclass(frozen=True)
class ProxyInfo:
    """代理端点。``dns=remote`` 表示目标域名由代理侧解析，本地 pin 无效。"""

    scheme: str
    host: str
    port: int | None
    dns: str


PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})
REMOTE_DNS_SCHEMES = frozenset({"http", "https", "socks5h"})


def parse_proxy(spec) -> ProxyInfo | None:
    """把 ``parse_url`` 的 dict 或代理 URL 字符串解析为 :class:`ProxyInfo`。"""

    if not spec:
        return None
    if isinstance(spec, ProxyInfo):
        return spec
    if isinstance(spec, str):
        try:
            parts = urlsplit(spec)
        except ValueError:
            return None
        scheme = (parts.scheme or "").lower()
        host = (parts.hostname or "").lower()
        try:
            port = parts.port
        except ValueError:
            return None
    elif isinstance(spec, dict):
        scheme = str(spec.get("scheme") or "").lower()
        host = str(spec.get("host") or "").lower()
        raw_port = spec.get("port")
        try:
            port = int(raw_port) if raw_port else None
        except (TypeError, ValueError):
            return None
    else:
        return None

    if scheme not in PROXY_SCHEMES or not host or not is_safe_host(host):
        return None
    return ProxyInfo(
        scheme=scheme,
        host=host,
        port=port or {"http": 80, "https": 443, "socks5": 1080, "socks5h": 1080}[scheme],
        dns="remote" if scheme in REMOTE_DNS_SCHEMES else "local",
    )


@dataclass(frozen=True)
class AllowEntry:
    """白名单条目：网段 + 可选端口；端口为 None 表示任意端口。"""

    network: ipaddress.IPv4Network | ipaddress.IPv6Network
    port: int | None = None


def parse_allow_list(spec: str | Iterable[str] | None) -> tuple[AllowEntry, ...]:
    """解析 ``"192.168.1.0/24,10.0.0.5:8080,[fd00::1]:443"`` 形式的白名单。"""

    if not spec:
        return ()
    if isinstance(spec, str):
        items = [s.strip() for s in spec.split(",")]
    else:
        items = [str(s).strip() for s in spec]

    entries: list[AllowEntry] = []
    for item in items:
        if not item:
            continue
        parsed = _parse_allow_item(item)
        if parsed is None:
            logger.warning("忽略无法解析的白名单条目: %r", item)
            continue
        net, port = parsed
        entries.append(AllowEntry(network=net, port=port))
    return tuple(entries)


def _parse_allow_item(item: str):
    """解析单个白名单条目，返回 ``(network, port)``；失败返回 None。

    优先按网段解析（兼容裸 IPv6 与 CIDR），失败再交给 stdlib 的 ``urlsplit``
    处理 ``ip:port`` / ``[v6]:port``，不自己写字符串切分。
    """

    try:
        return ipaddress.ip_network(item, strict=False), None
    except ValueError:
        pass

    try:
        parts = urlsplit(f"//{item}")
        host = parts.hostname
        if not host:
            return None
        port = parts.port
    except ValueError:
        return None

    try:
        net = ipaddress.ip_network(host, strict=False)
    except ValueError:
        return None
    return net, port


# NAT64 知名前缀：地址末 32 位就是真实的 IPv4 目标。
# 这类地址的 ``is_global`` 为 True 且没有 ``ipv4_mapped``，不单独处理会漏判。
NAT64_NET = ipaddress.ip_network("64:ff9b::/96")


def _embedded_v4(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> tuple[ipaddress.IPv4Address, ...]:
    """取出 IPv6 中内嵌的 IPv4（::ffff:、6to4、Teredo、NAT64），用于一致性判定。"""

    if addr.version != 6:
        return ()
    out: list[ipaddress.IPv4Address] = []
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped:
            out.append(addr.ipv4_mapped)
        if addr.sixtofour:
            out.append(addr.sixtofour)
        teredo = addr.teredo
        if teredo:
            # teredo = (server, client)，客户端地址才代表真实目标
            out.append(teredo[1])
        if addr in NAT64_NET:
            out.append(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
    return tuple(out)


@lru_cache(maxsize=8192)
def is_public_ip(ip: str) -> bool:
    """是否为公网地址。

    用 ``is_global`` 而不是硬编码网段，可覆盖 RFC1918、回环、链路本地、CGNAT
    (100.64.0.0/10)、云元数据、文档网段等。唯一例外是组播：``224.0.0.1`` 的
    ``is_global`` 在 CPython 3.13/3.14 都是 True，必须额外用 ``is_multicast`` 拦。
    """

    try:
        addr = ipaddress.ip_address(ip.strip())
    except ValueError:
        return False
    if any(not v4.is_global for v4 in _embedded_v4(addr)):
        return False
    return bool(addr.is_global) and not addr.is_multicast


def subject_of(user) -> str:
    """把用户对象映射为出站主体等级；``None`` 视为未登录。"""

    if not user:
        return "anon"
    if user.get("isadmin"):
        return "admin"
    return "admin" if "admin" in (user.get("role") or "") else "user"


@lru_cache(maxsize=1024)
def is_metadata_ip(ip: str) -> bool:
    """是否命中云元数据地址。"""

    try:
        addr = ipaddress.ip_address(ip.strip())
    except ValueError:
        return False

    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [addr, *_embedded_v4(addr)]
    for cand in candidates:
        for net in METADATA_NETS:
            if cand.version == net.version and cand in net:
                return True
    return False


def _default_port(scheme: str) -> int | None:
    return {"http": 80, "https": 443}.get(scheme)


class EgressGuard:  # pylint: disable=too-many-instance-attributes
    """按主体判定出站目标，并给出可锁定的 IP。

    :param mode: ``enforce`` 拦截；``log`` 只记录不拦截（仅用于排障/灰度）。
    :param allow_private_for: ``none`` / ``admin`` / ``user`` / ``all``。
    :param allow: 白名单条目（``AllowEntry`` 序列或原始字符串）。
    :param allow_for: 白名单适用的最低主体等级，默认 ``admin``。
    :param allow_metadata: 是否放行云元数据地址，默认 False。
    :param self_hosts: 本机地址集合（``config.bind`` 归一后的结果）。
    :param self_port: 本站端口（``config.port``）。
    :param resolver: 需提供 ``async resolve(host, port, family=0)``，默认用
        ``tornado.netutil.Resolver``；单测可注入假实现。
    """

    def __init__(
        self,
        *,
        mode: str = "enforce",
        allow_private_for: str = "admin",
        allow: str | Iterable[str] | None = None,
        allow_for: str = "admin",
        allow_metadata: bool = False,
        allow_proxy_for: str = "user",
        allow_remote_dns_proxy: bool = True,
        self_hosts: Sequence[str] = ("localhost", "127.0.0.1"),
        self_port: int = 80,
        dns_timeout: float = 3.0,
        dns_cache_ttl: float = 60.0,
        dns_cache_size: int = 1024,
        resolver=None,
    ):
        self.mode = (mode or "enforce").lower()
        self.allow_private_for = (allow_private_for or "admin").lower()
        self.allow_for = (allow_for or "admin").lower()
        self.allow_metadata = bool(allow_metadata)
        self.allow_proxy_for = (allow_proxy_for or "user").lower()
        self.allow_remote_dns_proxy = bool(allow_remote_dns_proxy)
        self.self_hosts = {h.lower() for h in self_hosts}
        self.self_port = int(self_port)
        self.dns_timeout = float(dns_timeout)
        self.dns_cache_ttl = float(dns_cache_ttl)
        self.allow_entries = parse_allow_list(allow)
        # 正负缓存分开：解析失败只做短 TTL 负缓存，避免拖慢重试又不长期记住故障。
        # 两者都用 cachetools.TTLCache（有界、按 TTL 过期），不再自写淘汰逻辑。
        self._dns_cache: TTLCache = TTLCache(maxsize=dns_cache_size, ttl=self.dns_cache_ttl)
        self._dns_negative: TTLCache = TTLCache(
            maxsize=dns_cache_size, ttl=min(self.dns_cache_ttl, 10.0)
        )
        self._resolver = resolver
        self._default_resolver = None

        if self.allow_private_for not in _ALLOW_RANK:
            raise ValueError(f"无效的 allow_private_for: {self.allow_private_for}")
        if self.allow_for not in _ALLOW_RANK:
            raise ValueError(f"无效的 allow_for: {self.allow_for}")
        if self.allow_proxy_for not in _ALLOW_RANK:
            raise ValueError(f"无效的 allow_proxy_for: {self.allow_proxy_for}")

    # ------------------------------------------------------------------ 公共 API

    async def check(
        self,
        url: str,
        *,
        subject: str = "anon",
        method: str = "GET",
        proxy=None,
        anchors: Sequence[tuple[str, int]] | None = None,
    ) -> Decision:
        """判定一次出站请求；被拒时抛 :class:`EgressDenied`。

        返回值中的 ``pinned`` 非空时，调用方必须把连接锁定到这些地址。
        ``proxy_dns=remote`` 表示目标域名由代理侧解析，此时 ``pinned`` 不能
        作为连接锁定依据，调用方须按代理端点 ``proxy_pinned`` 处理。

        :param anchors: 定向放行锚点，形如 ``((host, port), ...)``。命中的目标
            即使解析到私网/回环也放行，**但只对完全相同的 host:port 生效**，
            且不覆盖云元数据地址、不作用于代理端点。用于"服务端静态配置的
            固定上游落在内网"这一种情形（如自建 IdP），避免为此把白名单
            整体对 ``all`` 放开。默认 ``None`` 表示无锚点、行为与原来一致。
        """

        subject = (subject or "anon").lower()
        if subject not in _SUBJECT_RANK:
            raise ValueError(f"未知主体等级: {subject}")

        proxy_pinned: tuple[str, ...] = ()
        proxy_dns = ""
        if proxy:
            info = parse_proxy(proxy)
            if info is None:
                return self._deny(url, subject, "代理地址不合法")
            proxy_pinned = await self._check_proxy(info, subject)
            proxy_dns = info.dns
        extras = {"proxy_pinned": proxy_pinned, "proxy_dns": proxy_dns}

        parsed = self._parse(url)
        if parsed is None:
            return self._deny(url, subject, "URL 不合法或 scheme 不受支持")

        scheme, host, port, path, explicit_port = parsed

        # 1) 内部通道：api://
        if scheme == "api":
            return replace(self._check_internal_api(url, method), **extras)

        # 2) 内部通道：本站 + /util/
        if host in self.self_hosts and is_util_path(path):
            if self._is_self_origin(scheme, host, port):
                return Decision(internal=True, reason="self origin util", **extras)
            if not explicit_port and scheme == "http":
                # 模板里写死 http://localhost/util/... 时补回本站端口，否则请求会
                # 打到默认 80 端口（既连不上本站，也可能落到同机的其它服务）。
                # 只处理 http：https 省略端口时改写会破坏 TLS 语义。
                query = urlsplit(url).query
                rewritten = f"{scheme}://{host}:{self.self_port}{path}"
                if query:
                    rewritten = f"{rewritten}?{query}"
                return Decision(
                    internal=True,
                    rewritten_url=rewritten,
                    reason="self origin util (port normalized)",
                    **extras,
                )

        # 3) 目标判定
        anchored = self._anchored(host, port, anchors)
        decision = await self._check_target(url, scheme, host, port, subject, anchored)
        if decision is None:
            return self._deny(url, subject, "目标不在允许范围")
        return replace(decision, **extras)

    # ------------------------------------------------------------------ 内部实现

    async def _check_proxy(self, info: ProxyInfo, subject: str) -> tuple[str, ...]:
        """代理端点是一次真实直连出站，必须与目标 URL 用同一套策略判定。"""

        endpoint = f"{info.scheme}://{info.host}"
        if not self._proxy_allowed(subject):
            return self._deny(endpoint, subject, "主体不允许使用代理").pinned
        if info.dns == "remote" and not self.allow_remote_dns_proxy:
            return self._deny(
                endpoint, subject, "代理侧解析域名时本地校验失效"
            ).pinned

        literal = _as_ip(info.host)
        addrs = (
            [str(literal)]
            if literal is not None
            else await self._resolve(info.host, info.port)
        )
        if not addrs:
            return self._deny(endpoint, subject, "代理地址无法解析").pinned
        decision = self._judge(endpoint, addrs, info.port, subject)
        if decision is None:
            return self._deny(endpoint, subject, "代理地址不在允许范围").pinned
        return decision.pinned

    def _proxy_allowed(self, subject: str) -> bool:
        return _ALLOW_RANK[self.allow_proxy_for] >= _SUBJECT_RANK[subject]

    def _parse(self, url: str):
        if not isinstance(url, str) or not url:
            return None
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        scheme = (parts.scheme or "").lower()
        if scheme not in ("http", "https", "api"):
            return None
        if scheme == "api":
            return scheme, "", None, parts.path or "", False

        # 拒绝 http://user:pass@host/ 形式
        if parts.username or parts.password:
            return None
        host = (parts.hostname or "").strip().lower()
        if not host or not is_safe_host(host):
            # 解析器差异是 SSRF 的常见绕过面：我们与 curl 对同一个字符串的理解
            # 一旦不一致，RESOLVE 就钉不住 host，curl 会自己做 DNS。
            return None
        try:
            explicit_port = parts.port is not None
            port = parts.port or _default_port(scheme)
        except ValueError:
            return None
        path = parts.path or "/"
        return scheme, host, port, path, explicit_port

    def _check_internal_api(self, url: str, method: str) -> Decision:
        path = url[len("api://") :]
        if not is_util_path(path.split("?", 1)[0]):
            raise EgressDenied("api:// 仅支持 /util/*")
        if (method or "GET").strip().upper() not in ("GET", "POST"):
            raise EgressDenied("api:// 仅支持 GET/POST")
        target = f"{self._internal_base}/{path}"
        return Decision(internal=True, rewritten_url=target, reason="api scheme")

    @property
    def self_hosts_sorted(self) -> tuple[str, ...]:
        """稳定的本机地址顺序（``localhost`` 优先，便于生成可读 URL）。"""

        hosts = sorted(self.self_hosts)
        if "localhost" in self.self_hosts:
            hosts.remove("localhost")
            hosts.insert(0, "localhost")
        return tuple(hosts) or ("localhost",)

    @property
    def _internal_base(self) -> str:
        return f"http://{self.self_hosts_sorted[0]}:{self.self_port}"

    def _is_self_origin(self, scheme: str, host: str, port: int | None) -> bool:
        if scheme not in ("http", "https"):
            return False
        if port != self.self_port:
            return False
        return host in self.self_hosts

    async def _check_target(
        self, url: str, scheme: str, host: str, port, subject: str, anchored: bool = False
    ):
        """返回 Decision；不允许时返回 None（由调用方统一抛拒绝）。"""

        # 字面 IP 直接判定
        literal = _as_ip(host)
        if literal is not None:
            return self._judge(url, [str(literal)], port, subject, anchored)

        addrs = await self._resolve(host, port)
        if not addrs:
            return None
        return self._judge(url, addrs, port, subject, anchored)

    @staticmethod
    def _anchored(host: str, port, anchors: Sequence[tuple[str, int]] | None) -> bool:
        """目标是否命中定向放行锚点。

        只做**完全相等**的 host:port 比较：锚点来自服务端静态配置，不含用户输入，
        因此不需要再做规范化；反过来，正因为它不做网段/后缀匹配，才不能借锚点
        去访问"同一网段里的其它服务"。
        """

        if not anchors or port is None:
            return False
        target = (host.lower(), int(port))
        for anchor_host, anchor_port in anchors:
            if (str(anchor_host).lower(), int(anchor_port)) == target:
                return True
        return False

    async def _resolve(self, host: str, port: int | None) -> list[str]:
        key = (host, port or 80)
        cached = self._dns_cache.get(key)
        if cached is not None:
            return list(cached)
        if key in self._dns_negative:
            return []

        resolver = self._resolver
        if resolver is None:
            if self._default_resolver is None:
                # 延迟导入，便于无 tornado 环境做纯逻辑测试；实例复用避免每次解析
                # 都新建一个带线程池的 Resolver。
                from tornado.netutil import Resolver

                self._default_resolver = Resolver()
            resolver = self._default_resolver
        try:
            infos = await asyncio.wait_for(
                resolver.resolve(host, key[1]), timeout=self.dns_timeout
            )
        except Exception as exc:  # noqa: BLE001 - 解析失败/超时一律按拒绝处理
            logger.debug("解析失败 %s: %s", host, exc)
            self._dns_negative[key] = ()
            return []

        out: list[str] = []
        for info in infos:
            # tornado 返回 (family, (ip, port))；兼容 socket.getaddrinfo 的 5 元组
            sockaddr = info[1] if len(info) >= 2 else info
            ip = sockaddr[0] if isinstance(sockaddr, tuple) else sockaddr
            if isinstance(ip, str) and ip not in out:
                out.append(ip)
        self._dns_cache[key] = tuple(out)
        return out

    def _judge(
        self,
        url: str,
        addrs: Sequence[str],
        port,
        subject: str,
        anchored: bool = False,
    ) -> Decision | None:
        """对一组已解析地址做判定；全部合规才算通过。

        规则：公网地址对任何主体放行；私网地址需白名单命中，或主体等级达到
        ``allow_private_for``；只要有一个地址不合规，整条请求拒绝（防多 A 记录绕过）。

        ``anchored`` 为真表示目标命中了调用方给的定向放行锚点（见
        :meth:`check` 的 ``anchors``），私网地址因此放行。锚点**不能**覆盖云
        元数据：下面的元数据判定在锚点之前，且不看该参数。
        """

        # 元数据优先且不受白名单影响
        if not self.allow_metadata and any(is_metadata_ip(ip) for ip in addrs):
            return None

        if addrs and all(_in_fake_ip_net(ip) for ip in addrs):
            global _fake_ip_warned
            if not _fake_ip_warned:
                _fake_ip_warned = True
                logger.warning(
                    "解析结果落在 198.18.0.0/15（疑似 fake-IP/透明代理 DNS），IP 判定会失真；"
                    "请为容器配置真实 DNS 或关闭 fake-IP。示例目标：%s",
                    url,
                )

        allowed: list[str] = []
        for ip in addrs:
            if is_public_ip(ip):
                allowed.append(ip)
            elif (
                anchored
                or self._allowlisted(ip, port, subject)
                or self._private_allowed(subject)
            ):
                allowed.append(ip)
            else:
                return None
        if not allowed:
            return None
        return Decision(internal=False, pinned=tuple(allowed), reason="allowed")

    def _private_allowed(self, subject: str) -> bool:
        return _ALLOW_RANK[self.allow_private_for] >= _SUBJECT_RANK[subject]

    def _allowlisted(self, ip: str, port, subject: str) -> bool:
        if _ALLOW_RANK[self.allow_for] < _SUBJECT_RANK[subject]:
            return False
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        candidates = [addr, *_embedded_v4(addr)]
        for entry in self.allow_entries:
            for cand in candidates:
                try:
                    if cand not in entry.network:
                        continue
                except TypeError:
                    continue
                if entry.port is None or port is None or int(entry.port) == int(port):
                    return True
        return False

    def _deny(self, url: str, subject: str, reason: str) -> Decision:
        logger.warning("出站拒绝 subject=%s url=%s reason=%s", subject, _mask(url), reason)
        if self.mode == "log":
            return Decision(internal=False, pinned=(), reason=f"log-only:{reason}")
        raise EgressDenied(MSG_DENIED)


def _routable(ip: str, port: int) -> bool:
    """内核能否为该地址选到路由。

    对 UDP socket 做一次 ``connect``：只触发路由查找，不发送任何报文，没有匹配
    路由时直接返回 ``ENETUNREACH``。判断"钉这个地址后 curl 能否发起连接"时，
    用它比用一个固定的外部地址推断"本机有没有 IPv6"更准——路由按前缀匹配，
    不同目标可以落在不同的前缀上。
    """

    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    try:
        sock = socket.socket(family, socket.SOCK_DGRAM)
    except OSError:
        return False
    try:
        sock.connect((ip, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def preferred_single(
    addrs: Sequence[str], port: int = 0, *, routable: Callable | None = None
) -> str:
    """从已校验地址里挑一个用于单地址传输层：取第一个内核能路由到的地址。

    按解析顺序（系统已按 RFC 6724 的源地址选择排过序）逐个探测，跳过本机当前
    没有路由的地址。这样 IPv4 单栈主机不会钉到不可达的 IPv6，IPv6 单栈与双栈
    主机仍取系统首选；探测对象是目标自身的地址，不依赖任何外部地址。
    全部不可路由时仍返回首个地址，让失败以连接错误的形式暴露，而不是静默不钉。

    :param routable: 路由判定函数，默认 :func:`_routable`；供测试注入。
    """

    if not addrs:
        return ""
    check = routable or _routable
    for ip in addrs:
        if check(ip, port):
            return ip
    return addrs[0]


def pinned_hostname_mapping(url: str, decision: Decision) -> dict[str, str] | None:
    """给 ``SimpleAsyncHTTPClient`` 的官方 ``hostname_mapping`` 生成条目。

    Tornado 内部用 ``OverrideResolver`` 把 host 钉到指定 IP，重试路径因此不会
    再做一次 DNS 解析。一次映射只接受一个地址，多 A 记录时按
    :func:`preferred_single` 选择；内部通道不需要钉（目标本来就是固定的本机地址）。
    """

    if decision.internal or not decision.pinned:
        return None
    parts = urlsplit(url)
    host = parts.hostname
    if not host:
        return None
    port = parts.port or _default_port(parts.scheme) or 80
    return {host: preferred_single(decision.pinned, port)}


def _in_fake_ip_net(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr.version == 4 and addr in FAKE_IP_NET


def _as_ip(host: str):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


# host 里不该出现的字符：反斜杠是解析器差异的主要来源，``%`` 会引入百分号编码，
# ``#``/``?``/``/`` 本应被 URL 解析器截断，``@`` 会引入 userinfo。
_HOST_FORBIDDEN = frozenset("\\/%#?@")


def is_safe_host(host: str) -> bool:
    """host 是否“干净”到可以确信 curl 与我们的理解一致。

    用 ``yarl`` 做权威解析（拒绝反斜杠、拆出 userinfo、规范化 IPv6 字面量），
    再要求解析结果与传入的 host 完全一致——任何改写都说明我们与 curl 可能
    对同一字符串理解不同。这是“不重写 URL”的折中：模板里可能有签名 URL，
    重写会破坏签名，所以宁可拒绝有歧义的形态。
    """

    if not host or not host.isascii():
        return False
    # urlsplit().hostname 对 IPv6 字面量不带方括号，交给 yarl 前补回。
    candidate = f"[{host}]" if ":" in host else host
    try:
        parsed = URL(f"http://{candidate}/")
    except ValueError:
        return False
    if parsed.user is not None or parsed.password is not None:
        return False
    if (parsed.raw_host or "") != host:
        return False
    return not any(
        ch.isspace() or ord(ch) < 0x21 or ord(ch) == 0x7F or ch in _HOST_FORBIDDEN
        for ch in host
    )


def _mask(url: str) -> str:
    """日志里只保留 scheme 与 host，避免把 query 里的密钥写进日志。"""

    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid>"
    host = parts.hostname or ""
    return f"{parts.scheme}://{host}/..."


_default_guard: EgressGuard | None = None


def default_self_hosts() -> tuple[str, ...]:
    """本站地址集合（``api://`` 重写目标与 self-origin 判定共用）。"""

    import config

    hosts = {"localhost", "127.0.0.1", "::1"}
    bind = str(config.bind)
    if bind and bind not in ("0.0.0.0", "::"):
        hosts.add(bind)
    return tuple(hosts)


def get_guard() -> EgressGuard:
    """返回进程内共享的出站守卫，供所有传输实现复用。"""

    global _default_guard
    if _default_guard is None:
        import config

        _default_guard = EgressGuard(
            mode=config.egress_mode,
            allow_private_for=config.egress_allow_private_for,
            allow=config.egress_allow,
            allow_for=config.egress_allow_for,
            allow_metadata=config.egress_allow_metadata,
            allow_proxy_for=config.egress_allow_proxy_for,
            allow_remote_dns_proxy=config.egress_allow_remote_dns_proxy,
            self_hosts=default_self_hosts(),
            self_port=config.port,
            dns_timeout=config.egress_dns_timeout,
        )
    return _default_guard


def set_guard(guard: EgressGuard | None) -> None:
    """替换共享守卫，供测试注入。"""

    global _default_guard
    _default_guard = guard
