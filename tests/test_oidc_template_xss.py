# -*- coding: utf-8 -*-
"""OIDC 模板的 JS 上下文注入回归测试。

背景（PR #643 第二轮评审，维护者 a76yyyy 的 issuecomment-7434070430 第 3 点：
"请基于近期完成的多项安全修复重新审视PR可能存在的类似安全性问题"）：

`web/tpl/oidc_manage.html` 的解绑确认框原先写成

    onsubmit="return confirm('确定要解绑 {{ p.name }} 吗？…')"

`p.name` 来自管理员配置的 `OIDC_PROVIDERS[].name`。jinja 的 `autoescape=True`
在**HTML 上下文**里只转义 `& < > " '` 这五个字符，把 `'` 变成 `&#39;`；但浏览器在
把属性值交给 JS 引擎之前会先把实体解码回 `'`，于是 `&#39;` 在 `onsubmit` 属性里
等价于一个裸单引号 —— 引号闭合后即可注入表达式：

    name = "x'+(globalThis.PWN=1)+'"
    -> onsubmit="return confirm('确定要解绑 x'+(globalThis.PWN=1)+'' 吗？…')"

这不是理论推演：本文件的两个断言在修复前是 RED（见 test_javascript_context_*）。

修复：把文案搬到纯 HTML 属性 `data-confirm`（autoescape 在属性上下文是安全的），
`onsubmit` 变成不含任何插值的静态字符串 `return confirm(this.dataset.confirm)`。

本测试直接加载**真实模板文件**（不是复制一份模板），因此能对模板改动保持敏感。
"""
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import jinja2  # noqa: E402

TPL_DIR = os.path.join(ROOT, 'web', 'tpl')

# 一个会突破 JS 字符串字面量并执行表达式的 name。
# 修复前：`&#39;` 被浏览器解码回 `'`，闭合 confirm 的参数后执行 (globalThis.PWN=1)。
EVIL_NAME = "x'+(globalThis.PWN=1)+'"


class _Cfg:
    """模板里 `config.ga_key` 等少量属性的最小替身。"""

    ga_key = ''
    traceback_print = False
    autoreload = False


def _make_env():
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(TPL_DIR),
        extensions=['jinja2.ext.loopcontrols'],
        autoescape=True,
    )
    env.globals.update({
        'config': _Cfg(),
        'format_date': lambda value: '-',
        'varbinary2ip': lambda value: '',
        'version': 'test',
        'oidc_providers': [],
        'csrf_token': 'test-xsrf-token',
        'xsrf_form_html': lambda: '<input name="_xsrf" value="test-xsrf-token">',
        'static_url': lambda path: '/static/' + path,
    })
    return env


def _render_manage(name, bound=True):
    binding = {'subject': 'sub-1', 'email': 'u@example.test', 'ctime': 0} if bound else None
    return _make_env().get_template('oidc_manage.html').render(
        providers=[{'id': 'keycloak', 'name': name, 'icon': '', 'binding': binding}],
        bindings={},
        oidc_error='',
        current_user={'id': 1, 'nickname': 'u'},
    )


class JavaScriptContextInjectionTest(unittest.TestCase):
    """provider name 不得进入任何可执行的 JS 上下文。"""

    def test_onsubmit_contains_no_interpolation(self):
        """onsubmit 属性必须是静态字符串，不能内联任何模板值。"""
        html = _render_manage(EVIL_NAME)
        handlers = re.findall(r'onsubmit="([^"]*)"', html)
        self.assertTrue(handlers, '解绑表单应带 onsubmit 确认')
        for handler in handlers:
            self.assertNotIn('{{', handler)
            # 恶意 name 的任何片段都不应出现在 handler 里
            self.assertNotIn('globalThis.PWN', handler)
            self.assertNotIn("x'", handler)
            self.assertEqual('return confirm(this.dataset.confirm)', handler)

    def test_name_only_reaches_html_attribute_context(self):
        """恶意 name 只能出现在 HTML 属性值里，且引号被转义成实体。"""
        html = _render_manage(EVIL_NAME)
        # 出现在 data-confirm 属性中，单引号被 autoescape 转成 &#39;
        self.assertIn('data-confirm="确定要解绑 x&#39;+(globalThis.PWN=1)+&#39; 吗？', html)
        # 不应出现裸的单引号版本（那意味着插进了 JS 字符串字面量）
        self.assertNotIn("confirm('确定要解绑 x'", html)

    def test_legit_name_with_apostrophe_still_renders(self):
        """正常名字（含撇号）仍要正常显示，不能为了安全把功能弄坏。"""
        html = _render_manage("Google's SSO")
        self.assertIn('data-confirm="确定要解绑 Google&#39;s SSO 吗？', html)
        self.assertEqual(
            ['return confirm(this.dataset.confirm)'],
            re.findall(r'onsubmit="([^"]*)"', html),
        )

    def test_unbind_button_title_is_attribute_context(self):
        """title 属性同样是 HTML 上下文，转义后不可执行。"""
        html = _render_manage(EVIL_NAME)
        titles = re.findall(r'title="解绑 ([^"]*)"', html)
        self.assertTrue(titles)
        for title in titles:
            self.assertNotIn("'", title)  # 裸引号必须被转义
            self.assertIn('&#39;', title)


if __name__ == '__main__':
    unittest.main()
