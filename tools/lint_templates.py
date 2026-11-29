#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""模板语料静态检查：确认出站策略对存量模板"零意外拒绝"。

不联网、不执行模板，只解析每个请求的 URL / data，按 ``libs.net_guard`` 的规则做
静态判定。用来在改代码之前证明兼容性，也用来在 CI 里盯住新提交的模板。

检查项：

1. ``api://`` 路径必须在 ``/util/`` 下，方法必须是 GET/POST；
2. ``http(s)`` 字面 IP 不得指向私网/回环（``self-origin + /util/`` 例外）；
3. 不得使用 ``imgurl`` 非空值或 ``"img": "http...``（服务端取图已移除）。

用法::

    python tools/lint_templates.py [--port=8923] /path/to/qd-templates [/path/to/other ...]

``--port`` 用于按实际部署的 ``config.port`` 检查 self-origin 规则（默认 80）。
退出码：0 = 全部通过；1 = 存在违规。
"""

import json
import os
import sys
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from libs import net_guard as ng  # noqa: E402


def iter_entries(path):
    """兼容两种格式：qd 模板（list）与标准 HAR（log.entries）。"""

    try:
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)
    except Exception:  # noqa: BLE001
        return None

    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        log = data.get("log")
        if isinstance(log, dict) and isinstance(log.get("entries"), list):
            return [e for e in log["entries"] if isinstance(e, dict)]
    return None


def request_of(entry):
    req = entry.get("request")
    return req if isinstance(req, dict) else {}


def payload_of(req):
    data = req.get("data")
    if isinstance(data, dict):
        return data
    if isinstance(data, str):
        text = data.strip()
        if text.startswith("{"):
            try:
                return json.loads(text)
            except Exception:  # noqa: BLE001
                return {}
        return dict(parse_qsl(text))
    return {}


def check_url(url, method, guard):
    """返回 ``(kind, reason)``；``kind`` 为 ``deny`` / ``skip``。

    - ``deny``：违反出站策略，属于本次改动会拦下的东西；
    - ``skip``：静态阶段无法判定（变量 URL、控制语句），或模板本身早就写错
      （如 ``https:///{{domain}}/x``），改动前后都会失败，不计入兼容性结论。
    """

    if not isinstance(url, str) or not url.strip():
        return "URL 为空"

    stripped = url.strip()
    # 控制语句（{% if %} / {% for %} / {% endfor %} …）不是真实请求，跳过
    if stripped.startswith("{%") and stripped.endswith("%}"):
        return ("skip", "控制语句")
    # 整段由变量拼出的 URL（{{domain}}、{{jmUrlTmp}}/login …）静态阶段无法求值，
    # 交给运行期 guard 判定；此处跳过，避免把"变量化的正常模板"误报成违规。
    if stripped.startswith("{{"):
        return ("skip", "变量 URL")

    if stripped.startswith("api://"):
        path = url[len("api://") :].split("?", 1)[0]
        if not ng.is_util_path(path):
            return ("deny", f"api:// 路径超出 /util/：{url[:60]}")
        if (method or "GET").strip().upper() not in ("GET", "POST"):
            return ("deny", f"api:// 使用了不允许的方法 {method!r}")
        return None

    parts = urlsplit(stripped)
    if parts.scheme not in ("http", "https"):
        # 模板里出现 file:// / gopher:// 之类的直接算问题
        return ("deny", f"不支持的 scheme：{parts.scheme}")

    host = (parts.hostname or "").lower()
    if not host:
        return ("skip", "空 host（模板本身不合法）")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"

    if not ng.is_safe_host(host):
        return ("deny", f"host 含可疑字符（解析器差异风险）：{host[:40]}")

    if host in guard.self_hosts and port == guard.self_port and ng.is_util_path(path):
        return None

    try:
        addr = ng.ipaddress.ip_address(host)
    except ValueError:
        return None  # 域名：静态检查阶段按公网处理（运行期由 guard 解析后判定）

    return None if ng.is_public_ip(str(addr)) else ("deny", f"字面 IP 指向非公网：{host}")


def lint_repo(root, guard):
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        files.extend(os.path.join(dirpath, f) for f in filenames if f.endswith(".har"))

    violations = []
    skips = []
    entries_total = 0
    files_ok = 0

    for path in sorted(files):
        entries = iter_entries(path)
        if entries is None:
            violations.append((path, None, "无法解析为模板数组或 HAR"))
            continue
        files_ok += 1
        rel = os.path.relpath(path, root)
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            req = request_of(entry)
            if not req:
                continue
            entries_total += 1
            url = req.get("url", "")
            method = req.get("method", "GET")
            result = check_url(url, method, guard)
            if result:
                kind, reason = result
                if kind == "skip":
                    skips.append((rel, idx, reason))
                else:
                    violations.append((rel, idx, reason))
                continue
            body = payload_of(req)
            imgurl = str(body.get("imgurl") or "").strip()
            if imgurl:
                violations.append((rel, idx, f"使用 imgurl 让服务端取图：{imgurl[:50]}"))
                continue
            img = str(body.get("img") or "").strip()
            if img.startswith("http"):
                violations.append((rel, idx, "使用 img=http... 让服务端取图"))

    return files_ok, entries_total, violations, skips


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2

    port = 80
    roots = []
    for arg in argv[1:]:
        if arg.startswith("--port="):
            port = int(arg.split("=", 1)[1])
        else:
            roots.append(arg)

    guard = ng.EgressGuard(self_hosts=["localhost", "127.0.0.1"], self_port=port)

    total_violations = 0
    for root in roots:
        if not os.path.isdir(root):
            print(f"[跳过] 不是目录：{root}")
            continue
        files_ok, entries, violations, skips = lint_repo(root, guard)
        print(f"\n== {root}")
        print(
            f"   模板 {files_ok} 个，请求 {entries} 条，"
            f"违规 {len(violations)} 条，跳过 {len(skips)} 条"
        )
        for rel, idx, reason in violations[:20]:
            print(f"   - {rel}[{idx}]: {reason}")
        if len(violations) > 20:
            print(f"   ... 其余 {len(violations) - 20} 条省略")
        reasons = {}
        for _, _, reason in skips:
            key = reason.split("：")[0].split("（")[0]
            reasons[key] = reasons.get(key, 0) + 1
        if reasons:
            print(f"   跳过原因分布：{reasons}")
        total_violations += len(violations)

    print(f"\n合计违规：{total_violations}")
    return 0 if total_violations == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
