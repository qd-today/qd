# 安全政策

## 支持的版本

安全更新随发布标签释出，以下标签在本政策覆盖范围内：

| 标签 | 是否获得安全更新 |
| --- | --- |
| `latest` | :white_check_mark: |
| `lite-latest` | :white_check_mark: |
| `ja3-latest` | :white_check_mark: |
| `ja3-lite-latest` | :white_check_mark: |
| 历史日期标签(如 `20250803`) | :x: |
| `dev` 及个人构建 | :x: |

历史标签不再单独回补补丁，修复以新的发布标签释出。

## 报告漏洞

请勿通过公开 issue、讨论区或 Pull Request 报告安全问题。

- **首选渠道**: 仓库 Security 页面的私密报告入口(Report a vulnerability)。该渠道仅维护者可见，便于协商修复与披露时间。
- **备用渠道**: 邮件至 <q981331502@163.com>，标题注明 `[Security]`。请先描述问题类型与影响面，细节与样本可通过私密渠道再交换。

报告请包含以下信息：

- 受影响的功能与版本标签；
- 部署方式(容器或源码)与相关配置项；
- 复现步骤或最小复现；
- 影响面评估，以及是否已在其它环境被利用。

## 处理流程

1. 确认接收报告，评估影响范围与严重程度。
2. 必要时与报告者确认复现条件，修复细节通过私密渠道沟通。
3. 修复在私有分支完成，随下一个发布标签释出。
4. 修复发布后发布安全公告(GHSA)，并致谢报告者(如报告者同意)。

测试范围不包含对生产实例的拒绝服务测试、社会工程与物理访问；此类报告不作为安全问题受理。

## 支持范围

仅为官方镜像与仓库源码的默认配置提供安全支持。部署方自行修改网络边界、代理配置或运行环境后，相关风险由部署方评估。

## 已知依赖风险

### CVE-2026-85394（python-jose）—— 依赖已移除，暴露消除

| 项目 | 内容 |
| ---- | ---- |
| CVE 编号 | CVE-2026-85394 |
| 受影响组件 | `python-jose` |
| 影响版本 | `<= 3.5.0`（上游长期未发布修复版本） |
| CVSS | 3.1 = 9.1 / 4.0 = 9.3（critical） |
| 本仓库现状 | **`python-jose` 已从依赖中移除**（2026-12-06，见 `pyproject.toml` 的 OIDC 依赖段注释）。id_token 验签改用 `joserfc`（纯 Python），at_hash 借 `authlib` 的 `create_half_hash` 一个工具函数 |

**漏洞描述**：python-jose 在初始化 HMAC 校验路径时未正确校验「传入的是不是非对称密钥」，
会接受缺少 PEM armor / SSH 前缀的 DER 编码公钥。攻击者在**已持有服务方公钥**（JWKS 本身
是公开的）的前提下，可用该公钥作为 HMAC 密钥伪造 HS256 签名的 JWT，从而绕过签名校验。
利用前提是应用未显式限制可接受的算法集合（把 `HS*`/`none` 放进 `algorithms=` 允许列表）。

#### 处置沿革

1. **初期处置（python-jose 时期）**：本项目已建立显式算法白名单，`HS*` 与 `none` 从未
   进入允许列表，利用前提在本仓库不成立（当时的完整论证见本节 git 历史旧版）。
2. **根治（2026-12-06）**：上游迟迟不发修复版，「跟踪上游修复」的跟踪动作成为死路，
   故直接以 `joserfc` + `authlib` 替换 `python-jose`；`ecdsa`/`pyasn1`/`rsa` 连带移除，
   `uv.lock` 净减 2 个包、原生依赖零新增（两者共同依赖 cryptography，基线已含）。
   **依赖扫描器不应再基于本仓库锁文件命中该 CVE**；若旧镜像/旧锁文件仍命中，属
   移除前的产物残留，重建镜像即消除。
3. **白名单策略在换库后保留且加严**：`HS*` 与 `none` 仍被显式排除——joserfc 的默认
   注册表里也含这两个家族，白名单必须由我们掌控而不是靠库的默认值。

- 白名单常量：`libs/oidc.py` 的 `SUPPORTED_ID_TOKEN_ALGS`（`libs/oidc.py:48`），换库后
  为 9 元：`RS256/RS384/RS512`、`ES256/ES384/ES512`、`PS256/PS384/PS512`。
  PS* 恢复入选是因为 joserfc 注册表含全部 PS*（此前移除系 python-jose 不支持，
  理由已不存在），且 Keycloak discovery 默认宣称 PS*；仍不含任何 `HS*` 或 `none`。
- 生效路径：`libs/oidc.py` 的 `_resolve_algorithms()`（`libs/oidc.py:374`）取发现文档
  `id_token_signing_alg_values_supported` 与上述白名单的**交集**；交集为空时直接抛
  `OidcError('invalid_id_token', 'no supported id_token signing algorithm')`，
  绝不回退到「不加限制」。
- 交集结果作为 `algorithms=` 传入 `joserfc.jwt.decode(...)`。joserfc 只验签名、不校验
  claims，iss/aud/exp/nbf/nonce/at_hash/sub 全部在 `libs/oidc.py` 手动校验
  （时钟偏差容忍同样手动判定：`ID_TOKEN_LEEWAY=60`，`libs/oidc.py:58`）。

对应的拒绝用例（`tests/test_oidc_jwt.py`，全部离线自签，不依赖外部 IdP）：

- `tests/test_oidc_jwt.py:165` `test_algorithm_confusion_hs256_signed_with_rsa_public_key_is_rejected`
  —— 直接用 RSA 公钥签 HS256 的算法混淆攻击；
- `tests/test_oidc_jwt.py:194` `test_hs256_rejected_even_if_discovery_advertises_it`
  —— 发现文档声明 HS256 时仍拒绝；
- `tests/test_oidc_jwt.py:201` `test_hs256_with_oct_jwks_key_is_rejected_by_the_allowlist_alone`
  —— 仅靠白名单即拒绝类型正确的 oct 密钥；
- `tests/test_oidc_jwt.py:244` `test_alg_none_is_rejected`、
  `tests/test_oidc_jwt.py:249` `test_alg_none_rejected_even_when_discovery_advertises_none`
  —— `alg=none` 的拒绝；
- `tests/test_oidc_jwt.py:256` `test_allowlist_never_contains_hs_or_none`
  —— 策略断言：白名单常量本身不得出现 `HS*`/`none`，且必须恰好 9 元。
