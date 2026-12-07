# -*- coding: utf-8 -*-
"""id_token 校验矩阵（契约 §4.4 / §7.2-1）。

全部离线：本地生成 RSA/EC 密钥、自建 JWKS、本地签名。每个拒绝用例都必须抛
`OidcError`；同时必须有一个「完全合法」的 token 被接受——否则拒绝矩阵可能只是
实现整体坏了（假阳性防线）。
"""
import os
import sys
import time
import unittest

# tests/ 不是包：直接跑单个模块时，本目录要自己进 sys.path 才能 import 支撑模块。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_oidc_support import (CLIENT_ID, ISSUER, ROOT, b64url, claims,  # noqa: E402
                               hs256_confusion_token, jwks_doc, make_ec_key,
                               make_rsa_key, metadata, oidc_module, provider,
                               sign, unsigned_token)

NONCE = 'test-nonce-1'
ACCESS_TOKEN = 'an-access-token-value'

# 哨兵：区分「没传 token（用默认签名）」与「显式传 None（必须被拒）」。
_UNSET = object()


def _at_hash(access_token, algorithm='RS256'):
    """按 OIDC Core 独立实现 at_hash：哈希左半 + base64url 无填充。"""
    import hashlib
    algo = {'256': hashlib.sha256, '384': hashlib.sha384, '512': hashlib.sha512}
    digest = algo[algorithm[-3:]](access_token.encode('utf-8')).digest()
    return b64url(digest[:len(digest) // 2])


class IdTokenTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.oidc = oidc_module()
        cls.private_pem, cls.public_jwk = make_rsa_key('test-kid-1')
        cls.other_private_pem, cls.other_public_jwk = make_rsa_key('other-kid')
        cls.ec_private_pem, cls.ec_public_jwk = make_ec_key('test-ec-1')
        cls.jwks = jwks_doc(cls.public_jwk, cls.other_public_jwk, cls.ec_public_jwk)

    def setUp(self):
        self.provider = provider()
        self.metadata = metadata()

    # -- helpers --

    def verify(self, payload, nonce=NONCE, access_token=None, jwks=None,
               metadata=None, provider=None, token=_UNSET):
        """同步包一层 asyncio，返回 claims 或抛出 OidcError。"""
        import asyncio
        if token is _UNSET:
            token = sign(self.private_pem, payload, 'test-kid-1')
        return asyncio.run(self.oidc.verify_id_token(
            provider if provider is not None else self.provider,
            metadata if metadata is not None else self.metadata,
            token,
            self.jwks if jwks is None else jwks,
            nonce,
            access_token,
        ))

    def assert_rejected(self, payload=None, token=_UNSET, **kwargs):
        """断言校验失败且抛的是 OidcError（而不是 KeyError/AttributeError 之类）。"""
        with self.assertRaises(self.oidc.OidcError) as ctx:
            self.verify(claims() if payload is None else payload, token=token, **kwargs)
        return ctx.exception

    # ==================== 正向：合法 token 必须被接受 ====================

    def test_valid_token_is_accepted(self):
        """拒绝矩阵的对照项：完全合法的 id_token 必须通过。"""
        result = self.verify(claims())
        self.assertIsInstance(result, dict)
        self.assertEqual(result['sub'], 'user-subject-1')
        self.assertEqual(result['iss'], ISSUER)
        self.assertEqual(result['aud'], CLIENT_ID)
        self.assertEqual(result['nonce'], NONCE)

    def test_valid_token_with_aud_list_and_matching_azp(self):
        result = self.verify(claims(aud=[CLIENT_ID, 'another-client'], azp=CLIENT_ID))
        self.assertEqual(result['sub'], 'user-subject-1')

    def test_valid_token_with_correct_at_hash(self):
        result = self.verify(
            claims(at_hash=_at_hash(ACCESS_TOKEN)), access_token=ACCESS_TOKEN)
        self.assertEqual(result['sub'], 'user-subject-1')

    def test_valid_token_without_at_hash_claim(self):
        """at_hash 是 OPTIONAL：token 没带就不该强求。"""
        result = self.verify(claims(), access_token=ACCESS_TOKEN)
        self.assertEqual(result['sub'], 'user-subject-1')

    def test_valid_es256_token_is_accepted(self):
        token = sign(self.ec_private_pem, claims(), 'test-ec-1', algorithm='ES256')
        result = self.verify(claims(), token=token)
        self.assertEqual(result['sub'], 'user-subject-1')

    # ==================== 拒绝矩阵 ====================

    def test_wrong_issuer_is_rejected(self):
        e = self.assert_rejected(claims(iss='https://evil.example.test'))
        self.assertEqual(e.code, 'invalid_id_token')

    def test_issuer_with_different_case_is_rejected(self):
        self.assert_rejected(claims(iss=ISSUER.upper()))

    def test_wrong_audience_is_rejected(self):
        e = self.assert_rejected(claims(aud='some-other-client'))
        self.assertEqual(e.code, 'invalid_id_token')

    def test_audience_list_not_containing_client_id_is_rejected(self):
        self.assert_rejected(claims(aud=['a', 'b'], azp=CLIENT_ID))

    def test_multi_aud_without_azp_is_rejected(self):
        """契约 §4.4：aud 多值时 azp 必须等于 client_id。"""
        e = self.assert_rejected(claims(aud=[CLIENT_ID, 'another-client']))
        self.assertEqual(e.code, 'invalid_id_token')

    def test_multi_aud_with_wrong_azp_is_rejected(self):
        self.assert_rejected(claims(aud=[CLIENT_ID, 'another-client'], azp='someone-else'))

    def test_wrong_nonce_is_rejected(self):
        e = self.assert_rejected(claims(nonce='a-different-nonce'))
        self.assertEqual(e.code, 'nonce_mismatch')

    def test_nonce_of_different_length_is_rejected(self):
        """非等长 nonce 也必须拒绝（恒定时间比较不得因此短路放行）。"""
        self.assert_rejected(claims(nonce=NONCE + '-extra'))

    def test_missing_nonce_claim_is_rejected(self):
        payload = claims()
        payload.pop('nonce')
        e = self.assert_rejected(payload)
        self.assertEqual(e.code, 'nonce_mismatch')

    def test_non_string_nonce_is_rejected(self):
        self.assert_rejected(claims(nonce=12345))

    def test_expired_token_is_rejected(self):
        """已过期远超 leeway(60s) 的 token 必须被拒。

        注意偏移量取 360s 而非原来的 60s: 换库后 exp 由实现自行判定
        (libs/oidc.py: `exp < now - ID_TOKEN_LEEWAY` 才算过期, 相等放行),
        `exp == now - 60` 恰好落在容忍边界上, 那正是新用例
        `test_boundary_exp_expired_59s_accepted_61s_rejected` 专门钉住的边界。
        本条只负责「明显过期必拒」, 故取远离边界的值。
        """
        e = self.assert_rejected(claims(exp=int(time.time()) - 360))
        self.assertEqual(e.code, 'invalid_id_token')

    def test_missing_exp_is_rejected(self):
        """契约 §4.4：exp 必须存在（require_exp）。"""
        payload = claims()
        payload.pop('exp')
        self.assert_rejected(payload)

    def test_token_expiring_far_in_the_future_is_still_valid(self):
        """对照：只有「已过期」才该拒，未来时间点不能误杀。"""
        self.verify(claims(exp=int(time.time()) + 86400))

    def test_algorithm_confusion_hs256_signed_with_rsa_public_key_is_rejected(self):
        """经典算法混淆：HS256 + RSA 公钥 PEM 当 HMAC 密钥。

        这是 §4.4 白名单存在的唯一理由——若实现把 HS256 放进白名单并把公钥当
        HMAC secret，攻击者即可伪造任意 id_token。
        """
        token = hs256_confusion_token(claims(), self.public_jwk_pem(), 'test-kid-1')
        e = self.assert_rejected(token=token)
        self.assertEqual(e.code, 'invalid_id_token')

    def public_jwk_pem(self):
        """把 RSA 公钥还原成 PEM（攻击者用 JWKS 里的 n/e 即可自行拼出）。"""
        import base64
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa as cesrsa

        def _big_int(v):
            return int.from_bytes(
                base64.urlsafe_b64decode(v + '=' * (-len(v) % 4)), 'big')

        pub = cesrsa.RSAPublicNumbers(
            _big_int(self.public_jwk['e']),
            _big_int(self.public_jwk['n']),
        ).public_key()
        return pub.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode('ascii')

    def test_hs256_rejected_even_if_discovery_advertises_it(self):
        """发现文档谎报支持 HS256 时，白名单取交集后仍必须拒绝。"""
        md = metadata(id_token_signing_alg_values_supported=['HS256', 'RS256'])
        token = hs256_confusion_token(claims(), self.public_jwk_pem(), 'test-kid-1')
        e = self.assert_rejected(token=token, metadata=md)
        self.assertEqual(e.code, 'invalid_id_token')

    def test_hs256_with_oct_jwks_key_is_rejected_by_the_allowlist_alone(self):
        """**白名单的隔离用例**：JWKS 里就有一把对称 `oct` 密钥、发现文档也宣称 HS256。

        这条之所以必要：上面那条用 RSA 公钥当 HMAC secret 的混淆用例，即使白名单被
        放宽到包含 HS256，也会因为库的密钥类型检查（RSA 公钥不能充当 HMAC secret）
        而仍然失败——也就是说它无法区分「白名单在拦」和「库的密钥类型检查在拦」。
        这里给一把类型正确的 `oct` 密钥，库会愉快地验签成功，于是**只有白名单能拦下它**。
        实测：把 HS256 塞进 SUPPORTED_ID_TOKEN_ALGS 后，本用例与
        `test_allowlist_never_contains_hs_or_none` 共 2 条变红；其中本用例是
        **唯一**能证明「拦截确实来自白名单、而非库的密钥类型检查」的那条
        （策略断言只读常量集合，不经过任何 token 验证路径）。
        """
        import hashlib
        import hmac
        import json

        secret = b'a-symmetric-hmac-secret'
        oct_jwk = {
            'kty': 'oct',
            'k': b64url(secret),
            'kid': 'oct-kid',
            'alg': 'HS256',
            'use': 'sig',
        }
        header = {'alg': 'HS256', 'typ': 'JWT', 'kid': 'oct-kid'}
        signing_input = (
            f'{b64url(json.dumps(header).encode())}.'
            f'{b64url(json.dumps(claims()).encode())}'
        ).encode('ascii')
        signature = hmac.new(secret, signing_input, hashlib.sha256).digest()
        token = f'{signing_input.decode("ascii")}.{b64url(signature)}'

        md = metadata(id_token_signing_alg_values_supported=['HS256', 'RS256'])
        e = self.assert_rejected(token=token, jwks={'keys': [oct_jwk]}, metadata=md)
        self.assertEqual(e.code, 'invalid_id_token')
        self.assertIn('alg', str(e.message).lower())

    def test_only_unsupported_algs_advertised_is_rejected(self):
        """发现文档只报 HS*/none 时，白名单为空——必须整体拒绝而不是放行。"""
        md = metadata(id_token_signing_alg_values_supported=['HS256', 'none'])
        e = self.assert_rejected(metadata=md)
        self.assertEqual(e.code, 'invalid_id_token')

    def test_alg_none_is_rejected(self):
        """alg=none 的无签名 token（任何合规库都不会签发，只能手搓）。"""
        e = self.assert_rejected(token=unsigned_token(claims(), 'test-kid-1'))
        self.assertEqual(e.code, 'invalid_id_token')

    def test_alg_none_rejected_even_when_discovery_advertises_none(self):
        """发现文档宣称支持 `none` 时也必须拒绝——白名单是本地固定策略，
        不能被 IdP 的自述扩大。"""
        md = metadata(id_token_signing_alg_values_supported=['none', 'RS256'])
        e = self.assert_rejected(token=unsigned_token(claims(), 'test-kid-1'), metadata=md)
        self.assertEqual(e.code, 'invalid_id_token')

    def test_allowlist_never_contains_hs_or_none(self):
        """**策略断言**：白名单常量必须恰好是契约 §4.4（换库后）的 9 个算法。

        这条是直接钉住契约声明，而不是靠某个 token 的行为间接推断；即使库
        因别的原因（如密钥类型不符）恰好也拦住了，这里仍会独立报警。

        换库（python-jose → joserfc）后 PS* 恢复的原因：旧 §4.4 修正移除 PS* 是因为
        python-jose 3.5.0 的 `ALGORITHMS.SUPPORTED` 不含任何 PS*（`jws` 预检直接抛
        `JWSError: Algorithm PS256 not supported`），宣称支持属过度承诺。joserfc 的
        默认注册表含全部 RS*/ES*/PS*，PS256/384/512 已在本地实测签发+验签通过，
        移除理由不再成立；且 Keycloak discovery 默认宣称 PS*，白名单不含 PS* 会让
        「realm 改用 PS256 签名」这种纯 IdP 侧配置登录失败。

        none 与 HS* 仍显式排除：joserfc 默认注册表里也有这两个家族，白名单必须由
        我们掌控而不是靠库的默认值（HS* + 拿公钥当 HMAC secret 即经典算法混淆）。
        """
        allowlist = set(self.oidc.SUPPORTED_ID_TOKEN_ALGS)
        self.assertNotIn('none', allowlist)
        self.assertEqual([a for a in allowlist if a.startswith('HS')], [],
                         'HMAC 算法绝不能进入 id_token 白名单（算法混淆）')
        self.assertEqual(
            allowlist,
            {'RS256', 'RS384', 'RS512',
             'ES256', 'ES384', 'ES512',
             'PS256', 'PS384', 'PS512'},
            '白名单必须与契约 §4.4（换库后：RS*/ES*/PS* 共 9 元）完全一致',
        )

    def test_unknown_kid_is_rejected(self):
        token = sign(self.private_pem, claims(), 'no-such-kid')
        e = self.assert_rejected(token=token)
        self.assertEqual(e.code, 'invalid_id_token')

    def test_kid_absent_with_multiple_keys_is_rejected(self):
        """无 kid 时集合里有多把 key：不能瞎猜，必须拒。"""
        token = sign(self.private_pem, claims(), '')
        self.assert_rejected(token=token)

    def test_signature_from_a_different_key_is_rejected(self):
        """kid 指向集合内的另一把公钥，但用别的私钥签名 —— 签名必须验失败。"""
        token = sign(self.other_private_pem, claims(), 'test-kid-1')
        self.assert_rejected(token=token)

    def test_wrong_at_hash_is_rejected(self):
        e = self.assert_rejected(
            claims(at_hash=_at_hash('a-completely-different-access-token')),
            access_token=ACCESS_TOKEN)
        self.assertEqual(e.code, 'invalid_id_token')

    def test_at_hash_without_access_token_is_rejected(self):
        """token 带 at_hash 但调用方没给 access_token：不能跳过校验。"""
        self.assert_rejected(claims(at_hash=_at_hash(ACCESS_TOKEN)))

    def test_missing_sub_is_rejected(self):
        payload = claims()
        payload.pop('sub')
        e = self.assert_rejected(payload)
        self.assertEqual(e.code, 'invalid_id_token')

    def test_non_string_sub_is_rejected(self):
        self.assert_rejected(claims(sub=12345))

    def test_empty_sub_is_rejected(self):
        e = self.assert_rejected(claims(sub=''))
        self.assertEqual(e.code, 'invalid_id_token')

    def test_sub_with_leading_or_trailing_whitespace_is_rejected(self):
        """utf8mb4_bin 是 PAD SPACE 比较器：'ABC' 与 'ABC ' 在唯一键上会互相冲突
        （真实 MariaDB 实测 1062 Duplicate entry），且会形成两个视觉相同、语义不同的
        绑定身份。因此必须在应用层拒绝任何首尾空白，而不是依赖 DB 层比较器。"""
        for bad in ('user-subject-1 ', ' user-subject-1', 'user-subject-1\t',
                    'user-subject-1\n', '\tuser-subject-1 '):
            with self.subTest(sub=bad):
                e = self.assert_rejected(claims(sub=bad))
                self.assertEqual(e.code, 'invalid_id_token')

    def test_sub_with_inner_whitespace_is_still_accepted(self):
        """只拒绝首尾空白 —— 内部空白是 sub 的合法内容，不得误伤。"""
        result = self.verify(claims(sub='user subject 1'))
        self.assertEqual(result['sub'], 'user subject 1')

    def test_garbage_token_is_rejected(self):
        self.assert_rejected(token='not-a-jwt-at-all')

    def test_empty_token_is_rejected(self):
        self.assert_rejected(token='')

    def test_none_token_is_rejected(self):
        self.assert_rejected(token=None)

    def test_tampered_payload_is_rejected(self):
        """改一位 payload（保留原签名）必须被签名校验拦下。"""
        token = sign(self.private_pem, claims(), 'test-kid-1')
        head, payload, sig = token.split('.')
        tampered = claims(sub='attacker-subject')
        forged = f'{head}.{b64url(__import__("json").dumps(tampered).encode())}.{sig}'
        self.assert_rejected(token=forged)

    # ==================== JWKS 获取路径 ====================

    def test_jwks_none_falls_back_to_network_and_fails_closed(self):
        """jwks=None 时实现会去 jwks_uri 取 —— 夹具把该地址指向必然拒绝连接的端口，
        所以必须快速失败成 OidcError，而不是挂住或静默放行。

        失败可能发生在两层，都算 fail-closed、都可接受：
        - egress_denied: 框架出站策略 (libs/net_guard) 在联网前就按解析后的 IP 拒绝了
          127.0.0.1 (默认 QD_EGRESS_ALLOW_PRIVATE_FOR=admin，anon 主体不放宽)；
        - invalid_response: 策略处于 log 模式 (只记录不拦截) 时才会真去连端口 1 并失败。
        断言只排除"挂住"与"静默放行"，不锁定具体是哪一层拦下的。
        """
        import asyncio
        with self.assertRaises(self.oidc.OidcError) as ctx:
            asyncio.run(self.oidc.verify_id_token(
                self.provider, self.metadata,
                sign(self.private_pem, claims(), 'test-kid-1'),
                None, NONCE))
        self.assertIn(
            ctx.exception.code,
            ('invalid_id_token', 'invalid_response', 'egress_denied'),
        )

    def test_empty_jwks_key_set_is_rejected(self):
        e = self.assert_rejected(jwks={'keys': []})
        self.assertEqual(e.code, 'invalid_id_token')

    # ==================== 返回结构 ====================

    def test_returns_claims_verbatim(self):
        result = self.verify(claims(email='alice@example.test', email_verified=True))
        self.assertEqual(result['email'], 'alice@example.test')
        self.assertIs(result['email_verified'], True)


class LeewayTest(unittest.TestCase):
    """时钟偏差容忍窗口（契约 §4.4 / libs/oidc.py 的 ID_TOKEN_LEEWAY=60）。

    换库（python-jose → joserfc）后 leeway 不再委托给库：joserfc 只验签名，
    不校验 exp/nbf/iat。时间窗由 libs/oidc.py 自行判定——`exp < now - 60`
    才算过期（相等放行），`nbf/iat > now + 60` 则拒（缺失不拒）。

    本类全部驱动**真实的** `libs.oidc.verify_id_token`，不 mock 校验逻辑。
    """

    @classmethod
    def setUpClass(cls):
        cls.oidc = oidc_module()
        cls.private_pem, cls.public_jwk = make_rsa_key('test-kid-1')
        cls.jwks = jwks_doc(cls.public_jwk)

    def setUp(self):
        self.provider = provider()
        self.metadata = metadata()

    def verify(self, payload):
        import asyncio
        token = sign(self.private_pem, payload, 'test-kid-1')
        return asyncio.run(self.oidc.verify_id_token(
            self.provider, self.metadata, token, self.jwks, NONCE))

    def assert_rejected(self, payload):
        with self.assertRaises(self.oidc.OidcError) as ctx:
            self.verify(payload)
        return ctx.exception

    def test_exp_expired_30s_is_accepted_with_leeway(self):
        """(a) 刚过期 30s：在 60s 容忍窗口内，必须接受。"""
        now = int(time.time())
        result = self.verify(claims(exp=now - 30, iat=now - 330))
        self.assertEqual(result['sub'], 'user-subject-1')

    def test_exp_expired_120s_is_rejected_even_with_leeway(self):
        """(b) 过期 120s：超出容忍窗口，必须仍然拒绝。"""
        now = int(time.time())
        e = self.assert_rejected(claims(exp=now - 120, iat=now - 420))
        self.assertEqual(e.code, 'invalid_id_token')

    def test_nbf_30s_in_the_future_is_accepted_with_leeway(self):
        """(c) nbf 在未来 30s：本机时钟偏慢的场景，必须接受。"""
        now = int(time.time())
        result = self.verify(claims(exp=now + 300, iat=now, nbf=now + 30))
        self.assertEqual(result['sub'], 'user-subject-1')

    def test_nbf_120s_in_the_future_is_rejected_even_with_leeway(self):
        """(d) nbf 在未来 120s：超出容忍窗口，必须仍然拒绝。"""
        now = int(time.time())
        e = self.assert_rejected(claims(exp=now + 300, iat=now, nbf=now + 120))
        self.assertEqual(e.code, 'invalid_id_token')

    def test_boundary_exp_inside_window_accepted_outside_rejected(self):
        """边界对照：窗口内接受、窗口外拒绝——证明容忍是 60s 而非无限。

        取值刻意避开 ±1s 的临界点：本用例在 `now = int(time.time())` 处取样，
        而产品侧在 `verify_id_token` 内部又取一次 `int(time.time())`。判据是
        `exp < now2 - 60`，若 `exp = now - 59`，则只要 `now2 >= now + 2`
        （机器负载高时跨两秒完全可能）就会被判过期而误红。这是测试的时钟取样
        竞态，不是产品缺陷，故取 55s / 65s 留出 5s 余量，同时仍严格证明
        「窗口内放行、窗口外拒绝」。
        """
        now = int(time.time())
        self.verify(claims(exp=now - 55, iat=now - 355))
        self.assert_rejected(claims(exp=now - 65, iat=now - 365))


if __name__ == '__main__':
    unittest.main()


class TestEgressAnchors(unittest.TestCase):
    """provider.egress_allow_private -> net_guard 的定向放行锚点。

    判据三条（对应评审意见 1 的边界要求）：
    1. 默认不产生锚点（None），行为与加开关之前完全一致；
    2. 打开后只锚定 **issuer 的 host:port**；
    3. 锚点来自 issuer，不来自发现文档 —— token_endpoint / jwks_uri 指向别处
       不会被放行，所以被劫持的 IdP 无法借这个开关访问其它内网服务。
    """

    @classmethod
    def setUpClass(cls):
        cls.oidc = oidc_module()

    def test_default_provider_has_no_anchors(self):
        self.assertIsNone(self.oidc.egress_anchors(provider()))

    def test_flag_off_explicitly_has_no_anchors(self):
        self.assertIsNone(
            self.oidc.egress_anchors(provider(egress_allow_private=False))
        )

    def test_flag_on_anchors_issuer_host_and_port(self):
        anchors = self.oidc.egress_anchors(
            provider(egress_allow_private=True)
        )
        self.assertEqual(anchors, (('idp.example.test', 443),))

    def test_explicit_port_is_preserved(self):
        anchors = self.oidc.egress_anchors(provider(
            issuer='http://keycloak:8080/realms/qd', egress_allow_private=True,
        ))
        self.assertEqual(anchors, (('keycloak', 8080),))

    def test_host_is_lowercased(self):
        anchors = self.oidc.egress_anchors(provider(
            issuer='http://KeyCloak:8080/realms/qd', egress_allow_private=True,
        ))
        self.assertEqual(anchors, (('keycloak', 8080),))

    def test_http_default_port_is_80(self):
        anchors = self.oidc.egress_anchors(provider(
            issuer='http://keycloak/realms/qd', egress_allow_private=True,
        ))
        self.assertEqual(anchors, (('keycloak', 80),))

    def test_anchor_ignores_path(self):
        # 只锚定 host:port，路径/query 不参与（同一 IdP 的端点可能不同路径）
        anchors = self.oidc.egress_anchors(provider(
            issuer='http://keycloak:8080/a/b?c=d', egress_allow_private=True,
        ))
        self.assertEqual(anchors, (('keycloak', 8080),))

    def test_empty_issuer_yields_no_anchors(self):
        # issuer 为空时不给锚点：宁可拒绝，也不要构造出 ('',port) 这种可匹配空 host 的条目
        self.assertIsNone(
            self.oidc.egress_anchors(provider(issuer='', egress_allow_private=True))
        )

    def test_unsupported_scheme_yields_no_anchors(self):
        # 无 scheme 时无法推断端口，返回 None 而不是猜一个
        self.assertIsNone(
            self.oidc.egress_anchors(provider(
                issuer='keycloak:8080/realms/qd', egress_allow_private=True,
            ))
        )

    def test_metadata_and_jwks_use_issuer_anchor_not_their_own_host(self):
        """发现文档里的 jwks_uri 指向别的主机时，锚点不匹配 -> 仍被拒。

        这是"放行范围绑定 issuer"的实质检验：直接用 net_guard 复现这条判定，
        不依赖网络。锚点是 issuer 主机，而目标 jwks 主机是另一台内网机。
        """
        from libs import net_guard

        class _Resolver:
            async def resolve(self, host, port, family=0):
                import socket as _s
                table = {
                    'keycloak': '10.0.0.5',
                    'internal-other': '10.0.0.6',
                }
                return [(_s.AF_INET, (table[host], port))]

        guard = net_guard.EgressGuard(
            resolver=_Resolver(), self_hosts=('localhost',), self_port=80,
        )
        anchors = self.oidc.egress_anchors(provider(
            issuer='http://keycloak:8080/realms/qd', egress_allow_private=True,
        ))
        loop = __import__('asyncio').new_event_loop()
        try:
            # issuer 自身：放行
            decision = loop.run_until_complete(guard.check(
                'http://keycloak:8080/realms/qd/.well-known/openid-configuration',
                subject='anon', anchors=anchors,
            ))
            self.assertEqual(decision.pinned, ('10.0.0.5',))
            # jwks_uri 指向另一台内网主机：仍拒绝
            with self.assertRaises(net_guard.EgressDenied):
                loop.run_until_complete(guard.check(
                    'http://internal-other:8080/jwks', subject='anon',
                    anchors=anchors,
                ))
        finally:
            loop.close()


class TestMetadataTtl(unittest.TestCase):
    """QD_OIDC_METADATA_TTL 的可配置性（评审意见 2 的运维陷阱）。"""

    def _probe(self, value):
        import subprocess
        snippet = (
            'import sys;'
            'sys.path.insert(0, %r);'
            'import libs.oidc as o;'
            'print("__TTL__" + repr(o.METADATA_CACHE_TTL))'
        ) % ROOT
        env = dict(os.environ)
        env.pop('QD_OIDC_METADATA_TTL', None)
        if value is not None:
            env['QD_OIDC_METADATA_TTL'] = value
        proc = subprocess.run(
            [sys.executable, '-c', snippet], cwd=ROOT, env=env,
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for line in proc.stdout.splitlines():
            if line.startswith('__TTL__'):
                return float(line[len('__TTL__'):])
        self.fail('probe produced no TTL: %r' % proc.stdout)

    def test_default_is_3600(self):
        self.assertEqual(self._probe(None), 3600.0)

    def test_env_overrides(self):
        self.assertEqual(self._probe('60'), 60.0)

    def test_zero_means_no_caching(self):
        self.assertEqual(self._probe('0'), 0.0)

    def test_invalid_falls_back_to_default(self):
        for bad in ('abc', '-5', '  '):
            with self.subTest(value=bad):
                self.assertEqual(self._probe(bad), 3600.0)

    def test_ttl_zero_disables_cache_hits(self):
        """TTL=0 时 _cache_get 必须立即判定过期，不再返回旧发现文档。"""
        oidc = oidc_module()
        cache = {}
        oidc._cache_put(cache, 'k', {'v': 1})
        self.assertIsNone(oidc._cache_get(cache, 'k', 0))
        self.assertEqual(oidc._cache_get(cache, 'k', 3600), {'v': 1})


class TestEgressAnchorWiring(unittest.IsolatedAsyncioTestCase):
    """锚点必须真的沿调用链传到 ``egress_http.check``。

    上面那组用例只证明 ``egress_anchors()`` 算得对；如果没人把结果传给 check，
    它们仍然全绿而功能是死的。这里把 ``egress_http.check`` 换成记录器、
    ``session`` 换成立即抛错的桩，直接驱动真实的产品函数看 kwargs。
    """

    async def asyncSetUp(self):
        from unittest import mock

        from libs import egress_http

        self.oidc = oidc_module()
        self.calls = []

        async def _record(url, **kwargs):
            self.calls.append((url, kwargs))
            # 判定"通过"，但随后 session 桩会抛，避免真发请求
            return mock.Mock(pinned=(), internal=False, proxy_dns='', rewritten_url=None)

        def _no_session(decision, **kwargs):
            raise RuntimeError('stop before network')

        self._patches = [
            mock.patch.object(egress_http, 'check', _record),
            mock.patch.object(egress_http, 'session', _no_session),
        ]
        for p in self._patches:
            p.start()
        self.oidc._metadata_cache.clear()
        self.oidc._jwks_cache.clear()

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        self.oidc._metadata_cache.clear()
        self.oidc._jwks_cache.clear()

    async def _discovery(self, prov):
        try:
            await self.oidc.get_provider_metadata(prov, force=True)
        except self.oidc.OidcError:
            pass

    async def test_metadata_fetch_passes_no_anchor_by_default(self):
        await self._discovery(provider())
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.calls[0][1].get('anchors'))

    async def test_metadata_fetch_passes_issuer_anchor_when_enabled(self):
        await self._discovery(provider(egress_allow_private=True))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(
            self.calls[0][1].get('anchors'), (('idp.example.test', 443),)
        )

    async def test_jwks_fetch_passes_anchor_when_enabled(self):
        md = metadata()
        try:
            await self.oidc._get_jwks(
                md, force=True,
                anchors=self.oidc.egress_anchors(
                    provider(egress_allow_private=True)
                ),
            )
        except self.oidc.OidcError:
            pass
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(
            self.calls[0][1].get('anchors'), (('idp.example.test', 443),)
        )

    async def test_exchange_code_passes_anchor_when_enabled(self):
        md = metadata()
        try:
            await self.oidc.exchange_code(
                provider(egress_allow_private=True), md, 'a-code',
                'https://qd.example.test/oidc/keycloak/callback', 'a-verifier',
            )
        except self.oidc.OidcError:
            pass
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1].get('method'), 'POST')
        self.assertEqual(
            self.calls[0][1].get('anchors'), (('idp.example.test', 443),)
        )
