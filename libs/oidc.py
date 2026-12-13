#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Created on 2026-11-07

'''
OIDC (OpenID Connect) 核心逻辑

- 发现文档 / JWKS 获取与进程内缓存
- 授权 URL 构造 (强制 PKCE S256)
- 授权码换 token (client_secret_post / client_secret_basic)
- id_token 校验 (joserfc 验签 + authlib at_hash, 显式算法白名单)

本模块不处理任何 Web 路由与 Cookie, 由 web/handlers/oidc.py 负责。
'''

import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import urlencode, urlsplit

import aiohttp
# 验签用 joserfc; at_hash 的哈希口径借 authlib 的 create_half_hash (左半摘要 +
# base64url 去填充), 只借这一个工具函数, 不引它的 httpx client 集成栈——那会与
# libs/egress_http.py 的 aiohttp 连接钉住 (PinnedResolver) 冲突。
from authlib.oidc.core.util import create_half_hash
from joserfc import jwt as joserfc_jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

import config
from libs import egress_http, net_guard
from libs.log import Log

logger_oidc = Log('QD.OIDC').getlogger()

# 允许的 id_token 签名算法白名单: 只接受非对称签名, 明确排除 none / HS*。
# 换库后 PS* 重新可用: python-jose 的 ALGORITHMS.SUPPORTED 里没有任何 PS*
# (RSA_DS 只有 RS256/RS384/RS512), 而 Keycloak 的 discovery 文档默认就宣称支持
# PS*, 于是「realm 改用 PS256 签名」这种纯 IdP 侧配置会让登录失败, 且失败信息
# (cannot construct JWKS key) 指向错误方向。joserfc 的默认注册表含全部 PS*。
# 仍须显式排除 none 与 HS*: joserfc 默认注册表里也有这两个家族, 白名单必须由我们
# 掌控而不是靠库的默认值。取舍详见 pyproject.toml 的 OIDC 依赖段。
SUPPORTED_ID_TOKEN_ALGS = frozenset(
    (
        'RS256', 'RS384', 'RS512',
        'ES256', 'ES384', 'ES512',
        'PS256', 'PS384', 'PS512',
    )
)

# exp/nbf/iat 允许的时钟偏差 (秒)。joserfc 不做 leeway, 故由本模块自己判定;
# 判据是「严格小于 now - leeway 才算过期」, 相等时放行。
ID_TOKEN_LEEWAY = 60

# 发现文档 / JWKS 缓存 TTL (秒)。
# 白名单 alg 取值依赖发现文档的 id_token_signing_alg_values_supported, 因此 IdP
# 换了签名算法族后, 进程内旧缓存会让校验报 "disallowed id_token alg" 最长一个
# TTL。可用 QD_OIDC_METADATA_TTL 覆盖 (设 0 表示不缓存, 每次登录都重新发现);
# 非数字或负数按默认值处理, 不让一个笔误把缓存永久关掉。
_DEFAULT_METADATA_CACHE_TTL = 3600


def _env_ttl(name, default):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger_oidc.warning('环境变量 %s 不是数字 (%r), 使用默认值 %ss', name, raw, default)
        return default
    if value < 0:
        logger_oidc.warning('环境变量 %s 为负数 (%r), 使用默认值 %ss', name, raw, default)
        return default
    return value


METADATA_CACHE_TTL = _env_ttl('QD_OIDC_METADATA_TTL', _DEFAULT_METADATA_CACHE_TTL)
JWKS_CACHE_TTL = 3600

DEFAULT_TIMEOUT = 15.0
MAX_RESPONSE_BYTES = 1024 * 1024


class OidcError(Exception):
    '''
    OIDC 流程错误

    code 取值:
        provider_not_found / discovery_failed / metadata_invalid /
        token_exchange_failed / invalid_id_token / nonce_mismatch /
        email_missing / invalid_response / state_mismatch / egress_denied ...
    '''

    def __init__(self, code, message=None):
        self.code = code
        self.message = message or code
        super().__init__(self.message)

    def __str__(self):
        return '%s: %s' % (self.code, self.message)


# ===================== PKCE =====================


def _b64url_nopad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def generate_pkce_pair():
    '''生成 PKCE (code_verifier, code_challenge), 使用 S256 方式。'''
    code_verifier = _b64url_nopad(secrets.token_bytes(32))
    return code_verifier, pkce_challenge(code_verifier)


def pkce_challenge(code_verifier: str) -> str:
    '''按 RFC 7636 S256 计算 code_challenge。'''
    if not code_verifier:
        raise OidcError('invalid_request', 'code_verifier is empty')
    digest = hashlib.sha256(code_verifier.encode('ascii')).digest()
    return _b64url_nopad(digest)


def generate_state():
    return _b64url_nopad(secrets.token_bytes(24))


def generate_nonce():
    return _b64url_nopad(secrets.token_bytes(24))


# ===================== 进程内缓存 =====================

_metadata_cache = {}  # provider_id -> {'data': dict, 'ts': float}
_metadata_locks = {}  # provider_id -> asyncio.Lock
_jwks_cache = {}  # jwks_uri -> {'data': dict, 'ts': float}
_jwks_locks = {}  # jwks_uri -> asyncio.Lock


def _cache_get(cache, key, ttl):
    entry = cache.get(key)
    if not entry:
        return None
    if (time.time() - entry['ts']) >= ttl:
        return None
    return entry['data']


def _cache_put(cache, key, data):
    cache[key] = {'data': data, 'ts': time.time()}


def _get_lock(locks, key):
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock


def egress_anchors(provider):
    '''
    内网 IdP 的定向放行锚点, 供 libs.net_guard 的 ``anchors`` 参数使用。

    provider 配 ``egress_allow_private: true`` 时返回 ``((issuer_host, issuer_port),)``,
    否则返回 None —— 后者表示沿用全局出站策略, 行为与加这个开关之前完全一致。

    只锚定 **issuer 的 host:port**: 发现文档里的 token_endpoint / jwks_uri 是 IdP
    可控的, 它们若指向别的主机仍会被拒 (fail-closed)。这正是这条通道必须保住的
    边界 —— 放行的是「管理员静态配置的那一个上游」, 而不是「任意私网」。因此它
    不需要把全局白名单对 anon 主体放开 (那会连模板/任务里用户填的 URL 一起放行),
    也没有引入任何"OIDC 专属信任层", 只是给既有守卫多传一个锚点。
    '''
    if not provider.get('egress_allow_private'):
        return None
    issuer = (provider.get('issuer') or '').rstrip('/')
    try:
        parts = urlsplit(issuer)
    except ValueError:
        return None
    host = (parts.hostname or '').strip().lower()
    if not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is None:
        port = {'http': 80, 'https': 443}.get((parts.scheme or '').lower())
    if port is None:
        return None
    return ((host, int(port)),)


async def _http_get_json(url, egress_subject='anon', anchors=None):
    '''
    GET 一个 JSON 文档, 失败抛 OidcError(invalid_response), 不泄漏上游正文。

    出站判定复用框架既有的 libs.net_guard / libs.egress_http (与 libs/funcs.py、
    libs/fetcher.py、web/handlers/subscribe.py 同一套策略), 不自建信任层: 先按
    解析后的 IP 判定, 再把判定结果锁定到连接 (PinnedResolver) 以防 DNS rebinding。
    egress_subject 是发起判定的主体 (anon/user/admin), 取值与 net_guard.subject_of()
    一致; 默认 'anon' 是最严档, 漏传不会放宽策略。被拒时守卫自己已记 warning
    (含 subject/url/reason), 这里只把它转成 OidcError 让 handler 走既有的
    oidc_error 重定向, 不重复打日志。
    '''
    timeout = aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT)
    try:
        decision = await egress_http.check(
            url, subject=egress_subject, anchors=anchors
        )
        async with egress_http.session(decision, timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise OidcError(
                        'invalid_response',
                        'unexpected status %s from %s' % (resp.status, url),
                    )
                raw = await resp.content.read(MAX_RESPONSE_BYTES + 1)
    except net_guard.EgressDenied as e:
        raise OidcError('egress_denied', str(e)) from e
    except OidcError:
        raise
    except Exception as e:
        raise OidcError('invalid_response', '%s: %s' % (url, e)) from e

    if len(raw) > MAX_RESPONSE_BYTES:
        raise OidcError('invalid_response', 'response too large from %s' % url)
    try:
        data = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as e:
        raise OidcError('invalid_response', 'invalid JSON from %s: %s' % (url, e)) from e
    if not isinstance(data, dict):
        raise OidcError('invalid_response', 'JSON body from %s is not an object' % url)
    return data


async def _http_post_form_json(url, data, auth=None, egress_subject='anon', anchors=None):
    '''
    POST application/x-www-form-urlencoded, 返回 JSON; 不泄漏上游正文。

    出站判定同 _http_get_json (见其 docstring)。token_endpoint 来自发现文档, 即
    IdP 侧可控, 因此这里比发现文档本身是更实际的 SSRF 面: 被劫持的 IdP 可把
    token_endpoint 指向内网服务或云元数据地址, 接入守卫后这类目标会被拒绝
    (元数据地址对任何主体默认拒绝, 白名单不能覆盖)。
    '''
    timeout = aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT)
    try:
        decision = await egress_http.check(
            url, subject=egress_subject, method='POST', anchors=anchors
        )
        async with egress_http.session(decision, timeout=timeout) as session:
            async with session.post(url, data=data, auth=auth) as resp:
                raw = await resp.content.read(MAX_RESPONSE_BYTES + 1)
                status = resp.status
    except net_guard.EgressDenied as e:
        raise OidcError('egress_denied', str(e)) from e
    except Exception as e:
        raise OidcError('token_exchange_failed', '%s: %s' % (url, e)) from e

    if len(raw) > MAX_RESPONSE_BYTES:
        raise OidcError('token_exchange_failed', 'response too large from %s' % url)
    try:
        payload = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        raise OidcError(
            'token_exchange_failed',
            'non-JSON token response (status %s)' % status,
        )
    if not isinstance(payload, dict):
        raise OidcError('token_exchange_failed', 'token response is not an object')
    if status != 200 or 'error' in payload:
        # 只回传 error / error_description, 不透传完整正文
        err = payload.get('error') or ('http_%s' % status)
        desc = payload.get('error_description') or ''
        raise OidcError('token_exchange_failed', '%s %s' % (err, desc))
    return payload


# ===================== 发现文档 =====================


def _validate_metadata(provider, metadata):
    issuer = metadata.get('issuer')
    if not isinstance(issuer, str) or not issuer:
        raise OidcError('metadata_invalid', 'discovery document has no issuer')
    expected_issuer = (provider.get('issuer') or '').rstrip('/')
    if issuer.rstrip('/') != expected_issuer:
        raise OidcError(
            'metadata_invalid',
            'discovery issuer mismatch (expected %s)' % expected_issuer,
        )
    for key in ('authorization_endpoint', 'token_endpoint', 'jwks_uri'):
        value = metadata.get(key)
        if not isinstance(value, str) or not value:
            raise OidcError('metadata_invalid', 'discovery document has no %s' % key)
    return metadata


async def get_provider_metadata(provider, force=False, egress_subject='anon'):
    '''获取并缓存 OIDC 发现文档 (进程内缓存, TTL 见 METADATA_CACHE_TTL)。'''
    provider_id = provider['id']
    if not force:
        cached = _cache_get(_metadata_cache, provider_id, METADATA_CACHE_TTL)
        if cached is not None:
            return cached

    async with _get_lock(_metadata_locks, provider_id):
        if not force:
            cached = _cache_get(_metadata_cache, provider_id, METADATA_CACHE_TTL)
            if cached is not None:
                return cached
        issuer = (provider.get('issuer') or '').rstrip('/')
        if not issuer:
            raise OidcError('provider_not_found', 'provider %s has no issuer' % provider_id)
        url = issuer + '/.well-known/openid-configuration'
        anchors = egress_anchors(provider)
        try:
            metadata = await _http_get_json(
                url, egress_subject=egress_subject, anchors=anchors
            )
        except OidcError as e:
            if e.code == 'egress_denied':
                # 出站策略拒绝不是"连接发现失败", 保留原 code 以免被下面的
                # discovery_failed 吞掉 (两者的用户含义与处置方式都不同)
                raise
            raise OidcError('discovery_failed', 'discovery of %s failed: %s' % (provider_id, e.message)) from e
        _validate_metadata(provider, metadata)
        _cache_put(_metadata_cache, provider_id, metadata)
        return metadata


# ===================== JWKS =====================


async def _get_jwks(metadata, force=False, egress_subject='anon', anchors=None):
    # jwks_uri 同样来自发现文档 (IdP 侧可控), 是另一个 SSRF 面, 故一并纳入出站判定
    jwks_uri = metadata['jwks_uri']
    if not force:
        cached = _cache_get(_jwks_cache, jwks_uri, JWKS_CACHE_TTL)
        if cached is not None:
            return cached

    async with _get_lock(_jwks_locks, jwks_uri):
        if not force:
            cached = _cache_get(_jwks_cache, jwks_uri, JWKS_CACHE_TTL)
            if cached is not None:
                return cached
        jwks = await _http_get_json(
            jwks_uri, egress_subject=egress_subject, anchors=anchors
        )
        if not isinstance(jwks.get('keys'), list) or not jwks['keys']:
            raise OidcError('invalid_id_token', 'jwks_uri returned no keys')
        _cache_put(_jwks_cache, jwks_uri, jwks)
        return jwks


def _select_key(jwks, kid):
    keys = jwks.get('keys') or []
    if kid:
        for key in keys:
            if key.get('kid') == kid:
                return key
        return None
    # 无 kid: 仅当集合中只有一个 key 时才可用
    if len(keys) == 1:
        return keys[0]
    return None


# ===================== 授权 URL =====================


def build_authorize_url(provider, metadata, state, nonce, redirect_uri, code_challenge):
    '''构造授权端点 URL, 强制 PKCE S256。'''
    params = {
        'response_type': 'code',
        'client_id': provider['client_id'],
        'redirect_uri': redirect_uri,
        'scope': provider.get('scopes') or 'openid profile email',
        'state': state,
        'nonce': nonce,
        'code_challenge': code_challenge,
        'code_challenge_method': 'S256',
    }
    return metadata['authorization_endpoint'] + '?' + urlencode(params)


# ===================== 授权码换 token =====================


async def exchange_code(provider, metadata, code, redirect_uri, code_verifier,
                        egress_subject='anon'):
    '''用授权码换取 token, 返回 token 响应 dict。'''
    if not code:
        raise OidcError('invalid_request', 'authorization code is empty')

    data = {
        'grant_type': 'authorization_code',
        'code': code,
        'redirect_uri': redirect_uri,
        'client_id': provider['client_id'],
        'client_secret': provider['client_secret'],
        'code_verifier': code_verifier,
    }

    supported = metadata.get('token_endpoint_auth_methods_supported')
    use_basic = False
    if isinstance(supported, list) and supported:
        # 只有明确不支持 client_secret_post 时才退化到 HTTP Basic
        if 'client_secret_post' not in supported and 'client_secret_basic' in supported:
            use_basic = True

    # token_endpoint 同样用 issuer 锚点: 同一 IdP 的 token 端点与发现文档
    # 通常同源; 若 IdP 把 token_endpoint 指向别的主机, 锚点不匹配即被拒。
    anchors = egress_anchors(provider)

    if use_basic:
        auth = aiohttp.BasicAuth(provider['client_id'], provider['client_secret'])
        data.pop('client_id', None)
        data.pop('client_secret', None)
        return await _http_post_form_json(
            metadata['token_endpoint'], data, auth=auth,
            egress_subject=egress_subject, anchors=anchors,
        )

    return await _http_post_form_json(
        metadata['token_endpoint'], data, egress_subject=egress_subject,
        anchors=anchors,
    )


# ===================== id_token 校验 =====================


def _resolve_algorithms(provider, metadata):
    supported = metadata.get('id_token_signing_alg_values_supported')
    if isinstance(supported, list) and supported:
        allowlist = [alg for alg in supported if alg in SUPPORTED_ID_TOKEN_ALGS]
    else:
        allowlist = sorted(SUPPORTED_ID_TOKEN_ALGS)
    if not allowlist:
        raise OidcError('invalid_id_token', 'no supported id_token signing algorithm')
    return allowlist


def _read_unverified_header(id_token):
    '''只读 id_token 的 JOSE header 取 alg / kid, 不据此做任何信任判断。

    joserfc 没有 python-jose 的 get_unverified_header: 它的 jwt.decode 必须带 key,
    jws.deserialize_compact 也返回验签结果而非单纯的 header。而"先读 alg 过白名单、
    再据 kid 选钥"这一步绕不开读 header。这里只是解 JSON, 不涉及任何密码学;
    alg 仍须过 _resolve_algorithms 的白名单, 并由 joserfc_jwt.decode 的 algorithms
    参数再校验一次 (两层闸门)。
    '''
    segments = id_token.split('.')
    if len(segments) != 3:
        raise OidcError('invalid_id_token',
                        'id_token is not a compact JWS (expected 3 segments)')
    raw = segments[0]
    try:
        header = json.loads(base64.urlsafe_b64decode(raw + '=' * (-len(raw) % 4)))
    except (ValueError, TypeError) as e:
        raise OidcError('invalid_id_token',
                        'unparsable id_token header: %s' % e) from e
    if not isinstance(header, dict):
        raise OidcError('invalid_id_token', 'id_token header is not a JSON object')
    return header


async def verify_id_token(provider, metadata, id_token, jwks, nonce,
                          access_token=None, egress_subject='anon'):
    '''
    校验 id_token 并返回 claims。

    - jwks 非 None 时直接使用 (不做网络请求), 否则按 metadata['jwks_uri'] 获取
    - 未知 kid 时强制刷新一次 JWKS 再试
    - 任何失败抛 OidcError
    '''
    if not isinstance(id_token, str) or not id_token:
        raise OidcError('invalid_id_token', 'missing id_token')

    header = _read_unverified_header(id_token)

    alg = header.get('alg')
    kid = header.get('kid')
    allowlist = _resolve_algorithms(provider, metadata)
    if alg not in allowlist:
        raise OidcError('invalid_id_token', 'disallowed id_token alg: %s' % alg)

    if jwks is not None:
        jwks_sets = [jwks]
    else:
        anchors = egress_anchors(provider)
        jwks_sets = [await _get_jwks(
            metadata, egress_subject=egress_subject, anchors=anchors)]
        if _select_key(jwks_sets[0], kid) is None:
            # 未知 kid: 强制刷新一次
            jwks_sets.append(await _get_jwks(
                metadata, force=True, egress_subject=egress_subject,
                anchors=anchors))

    key_data = None
    for jwks_set in jwks_sets:
        key_data = _select_key(jwks_set, kid)
        if key_data is not None:
            break
    if key_data is None:
        raise OidcError('invalid_id_token', 'no matching JWKS key for kid')

    # 选钥: 由 joserfc 从原始 JWK 字典构造 key 对象。JWK 字典缺 kty 或整组都无法
    # 识别时 import_key_set 抛 MissingKeyError (它是 JoseError 分支), 故一并捕获。
    try:
        key = KeySet.import_key_set({'keys': [key_data]}).keys[0]
    except JoseError as e:
        raise OidcError('invalid_id_token', 'cannot construct JWKS key: %s' % e) from e

    # 验签: algorithms=allowlist 是第二层算法闸门 (第一层是上面的白名单预检),
    # 且它在验签之前生效。joserfc 不做 leeway, exp/nbf/iat 的时间窗由下面自己判定。
    try:
        rc = joserfc_jwt.decode(id_token, key, algorithms=allowlist)
    except JoseError as e:
        raise OidcError('invalid_id_token', 'id_token verification failed: %s' % e) from e
    claims = rc.claims

    # ---- claims 校验 ----
    # 全部保留本模块自己的语义, 不整体交给 authlib 的 IDToken.validate: 它不校验
    # 单值 aud 的值 (只查 aud 存在), 且把 iat 列为必需 claim (我们 require_iat 为
    # False), 两处都会造成与迁移前不同的行为。

    issuer = (provider.get('issuer') or '').rstrip('/')
    got_iss = claims.get('iss')
    if not isinstance(got_iss, str) or got_iss.rstrip('/') != issuer:
        raise OidcError('invalid_id_token', 'issuer mismatch')

    aud = claims.get('aud')
    auds = aud if isinstance(aud, list) else [aud]
    if not any(isinstance(a, str) and a == provider['client_id'] for a in auds):
        raise OidcError('invalid_id_token', 'audience mismatch')

    # aud 多值时必须校验 azp == client_id
    if isinstance(aud, list) and len(aud) > 1:
        if claims.get('azp') != provider['client_id']:
            raise OidcError('invalid_id_token', 'azp does not match client_id')

    now = time.time()
    # exp 必填; isinstance(True, int) 为真, 故显式排除 bool
    exp = claims.get('exp')
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        raise OidcError('invalid_id_token', 'exp is missing or not a number')
    # 判据: 严格小于 now - leeway 才算过期, 相等时放行
    if exp < (now - ID_TOKEN_LEEWAY):
        raise OidcError('invalid_id_token', 'token expired')
    # nbf / iat: 缺失不拒 (require_nbf / require_iat 均为 False)
    for field in ('nbf', 'iat'):
        value = claims.get(field)
        if value is None:
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise OidcError('invalid_id_token', '%s is not a number' % field)
        if value > (now + ID_TOKEN_LEEWAY):
            raise OidcError('invalid_id_token',
                            '%s is issued in the future' % field)

    # nonce: 恒定时间比较。用 bytes 而非 str —— secrets.compare_digest 对含非 ASCII
    # 字符的 str 会抛 TypeError: comparing strings with non-ASCII characters is not
    # supported, 而 nonce claim 来自 id_token 的 JSON, 完全可以是非 ASCII; 那样会把
    # 一次本应干净的 nonce_mismatch 变成未捕获异常 (HTTP 500)。
    token_nonce = claims.get('nonce')
    if not isinstance(token_nonce, str) or not secrets.compare_digest(
            token_nonce.encode('utf-8'), (nonce or '').encode('utf-8')):
        raise OidcError('nonce_mismatch', 'nonce does not match')

    # at_hash: 哈希口径借 authlib 的 create_half_hash (左半摘要 + base64url 去填充),
    # 我们只写常量时间比较。触发条件与迁移前一致: token 带 at_hash 且调用方传了
    # access_token 才校验, 避免对不发 at_hash 的 IdP 造成行为变更。
    at_hash = claims.get('at_hash')
    if at_hash:
        if access_token is None:
            raise OidcError('invalid_id_token',
                            'at_hash present but no access_token to verify against')
        if not isinstance(at_hash, str):
            raise OidcError('invalid_id_token', 'at_hash is not a string')
        half = create_half_hash(access_token, alg)
        if half is None:
            # create_half_hash 对无法映射到 hashlib 的 alg 返回 None —— fail-safe 拒,
            # 不能当成"无 at_hash 就跳过"
            raise OidcError('invalid_id_token',
                            'cannot verify at_hash for alg %s' % alg)
        if not hmac.compare_digest(half, at_hash.encode('utf-8')):
            raise OidcError('invalid_id_token', 'at_hash mismatch')

    sub = claims.get('sub')
    if not isinstance(sub, str) or not sub:
        raise OidcError('invalid_id_token', 'sub is missing or not a string')
    # 规范化: utf8mb4_bin 是 PAD SPACE 比较器, 'ABC' 与 'ABC ' 在唯一键上仍会冲突,
    # 且尾随空格会形成两个视觉相同、语义不同的绑定身份。拒绝任何首尾空白。
    if sub != sub.strip():
        raise OidcError('invalid_id_token', 'sub has leading/trailing whitespace')

    return claims
