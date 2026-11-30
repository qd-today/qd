# -*- coding: utf-8 -*-
"""归属校验的单元测试（不联网、不落库）。

用内存数据库驱动真实的 Tornado handler，按「本人 / 他人 / 管理员 / 匿名」四种身份
逐个访问受保护入口，断言状态码与数据是否被改写。

- 对象维度的接口（任务、模板）：只有对象归属者可读写。
- 用户维度的接口（推送配置、改密页）：本人或管理员可访问。
- 匿名请求在进入处理逻辑前被登录检查拦下：GET 跳转登录页，其余方法 403。
"""

import copy
import json
import os
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode

import umsgpack
import tornado.web
from tornado.testing import AsyncHTTPTestCase
from tornado.web import HTTPError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web.handlers import task as task_mod  # noqa: E402
from web.handlers import task_multi as task_multi_mod  # noqa: E402
from web.handlers import tpl as tpl_mod  # noqa: E402
from web.handlers import user as user_mod  # noqa: E402
from web.handlers.base import BaseHandler, session_version  # noqa: E402

PASSWORD = b'test-password'
ADMIN, OWNER, OTHER = 1, 2, 3

ROUTES = [
    *task_mod.handlers,
    *task_multi_mod.handlers,
    *tpl_mod.handlers,
    *user_mod.handlers,
]


def _same(value, expected):
    if expected is None:
        return value is None
    return value == expected or str(value) == str(expected)


def _pick(row, fields):
    """模拟真实数据层只返回所请求字段的行为。"""
    if row is None:
        return None
    return {key: row.get(key) for key in fields} if fields else dict(row)


class _Transaction:
    """带回滚的事务上下文：异常退出时恢复进入事务前的数据。"""

    def __init__(self, db):
        self._db = db
        self._snapshot = None

    async def __aenter__(self):
        self._snapshot = copy.deepcopy(self._db.data())

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self._db.restore(self._snapshot)
        return False


class FakeDB:
    """只实现被测接口会用到的那部分数据层。"""

    def __init__(self):
        now = time.time()
        self.users = {uid: self._user(uid, 'admin' if uid == ADMIN else '')
                      for uid in (ADMIN, OWNER, OTHER)}
        self.tasks = {10: self._task(10, OWNER), 11: self._task(11, OTHER),
                      12: self._task(12, OWNER)}
        self.tpls = {
            20: dict(id=20, userid=OWNER, public=0, _groups='None', sitename='t20'),
            21: dict(id=21, userid=None, public=1, _groups='None', sitename='t21'),
            22: dict(id=22, userid=OTHER, public=0, _groups='None', sitename='t22'),
        }
        self.tasklogs = {
            100: dict(id=100, taskid=10, success=1, ctime=now - 3600, msg='a'),
            101: dict(id=101, taskid=10, success=0, ctime=now - 7200, msg='b'),
        }
        self.redis = SimpleNamespace(is_evil=lambda ip, userid: False,
                                     evil=lambda ip, userid, incr: None)
        self.user = SimpleNamespace(get=self._get(self.users), mod=self._mod(self.users))
        # task.list 的第一个位置参数是 userid，其余 list 只接收关键字过滤条件
        self.task = SimpleNamespace(get=self._get(self.tasks), list=self._list(self.tasks, userid_first=True),
                                    mod=self._mod(self.tasks), delete=self._delete(self.tasks))
        self.tpl = SimpleNamespace(get=self._get(self.tpls), list=self._list(self.tpls),
                                   mod=self._mod(self.tpls), delete=self._delete(self.tpls))
        self.tasklog = SimpleNamespace(list=self._list(self.tasklogs),
                                      delete=self._delete(self.tasklogs))

    @staticmethod
    def _user(uid, role):
        return dict(
            id=uid, email=f'u{uid}@example.test', nickname=f'u{uid}', role=role,
            status='Enable', password=PASSWORD, barkurl='', skey='', wxpusher='',
            qywx_token='', tg_token='', dingding_token='', qywx_webhook='',
            wxpusher_spt='', diypusher='', noticeflg=1,
            push_batch=json.dumps({"sw": False, "time": 0, "delta": 86400}),
            logtime=json.dumps({"en": False}),
        )

    @staticmethod
    def _task(tid, uid):
        return dict(
            id=tid, tplid=20, userid=uid, disabled=False, ctime=time.time(),
            mtime=time.time(), next=None, _groups='None', note='n',
            pushsw=json.dumps({"logen": False, "pushen": True}),
            newontime=json.dumps(
                {"sw": False, "time": "00:10:10", "randsw": False, "tz1": 0, "tz2": 0}
            ),
            success_count=0, failed_count=0, last_failed_count=0, retry_count=8,
        )

    # ---- 供断言与事务使用 ----
    def data(self):
        return copy.deepcopy((self.users, self.tasks, self.tpls, self.tasklogs))

    snapshot = data

    def restore(self, snapshot):
        # 原地恢复：各数据层方法持有的是同一批字典对象
        for store, saved in zip((self.users, self.tasks, self.tpls, self.tasklogs), snapshot):
            store.clear()
            store.update(copy.deepcopy(saved))

    def transaction(self):
        return _Transaction(self)

    # ---- 通用数据层方法 ----
    @staticmethod
    def _get(store):
        async def get(key, fields=None, sql_session=None, **kwargs):
            return _pick(store.get(int(key)), fields)
        return get

    @staticmethod
    def _list(store, userid_first=False):
        if userid_first:
            async def list_(userid=None, fields=None, limit=None, sql_session=None, **kwargs):
                conditions = dict(kwargs) if userid is None else dict(userid=userid, **kwargs)
                return await FakeDB._filter(store, conditions, fields, limit)
        else:
            async def list_(fields=None, limit=None, sql_session=None, **kwargs):
                return await FakeDB._filter(store, kwargs, fields, limit)
        return list_

    @staticmethod
    async def _filter(store, conditions, fields, limit):
        # 路径参数是字符串，真实数据层会按列类型转换，这里按字面值比较
        rows = [row for row in store.values()
                if all(_same(row.get(k), v) for k, v in conditions.items())]
        rows.sort(key=lambda row: row['id'])
        return [_pick(row, fields) for row in rows[:limit]]

    @staticmethod
    def _mod(store):
        async def mod(key, sql_session=None, **kwargs):
            store[int(key)].update(kwargs)
        return mod

    @staticmethod
    def _delete(store):
        async def delete(key, sql_session=None):
            store.pop(int(key), None)
        return delete


class FakePusher:
    """自定义推送的替身：记录调用并返回成功，不产生任何网络请求。"""

    calls = []

    def __init__(self, *args, **kwargs):
        pass

    async def cus_pusher_send(self, diypusher, t, log):
        FakePusher.calls.append(dict(diypusher))
        return 'True'


class CheckUserIdTest(unittest.TestCase):
    """check_userid 的判定：URL 中的 userid 只对本人或管理员有效。"""

    @staticmethod
    def handler(user):
        handler = object.__new__(BaseHandler)
        handler._current_user = user
        handler.evil = lambda incr=1: None
        return handler

    def test_owner_passes_and_gets_int(self):
        self.assertEqual(self.handler({'id': 2, 'isadmin': False}).check_userid('2'), 2)

    def test_admin_may_address_other_users(self):
        self.assertEqual(self.handler({'id': 1, 'isadmin': True}).check_userid('2'), 2)

    def test_other_user_denied(self):
        with self.assertRaises(HTTPError) as ctx:
            self.handler({'id': 3, 'isadmin': False}).check_userid('2')
        self.assertEqual(ctx.exception.status_code, 401)

    def test_anonymous_denied(self):
        with self.assertRaises(HTTPError) as ctx:
            self.handler(None).check_userid('2')
        self.assertEqual(ctx.exception.status_code, 401)


class OwnershipTest(AsyncHTTPTestCase):
    OWNER_TASK, OTHER_TASK, SPARE_TASK = 10, 11, 12
    OWNER_TPL, PUBLIC_TPL, OTHER_TPL = 20, 21, 22

    def get_app(self):
        self.db = FakeDB()
        app = tornado.web.Application(
            ROUTES, cookie_secret='test-cookie-secret', login_url='/login',
            debug=False, autoreload=False,
        )
        app.db = self.db
        return app

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(BaseHandler, 'render', new_callable=mock.AsyncMock)
        self.render = patcher.start()
        self.addCleanup(patcher.stop)

    # ---- 请求辅助 ----
    def cookie(self, uid):
        payload = umsgpack.packb({'id': uid, 'v': session_version(PASSWORD)})
        signed = tornado.web.create_signed_value('test-cookie-secret', 'user', payload)
        return 'user=' + signed.decode()

    def request(self, method, path, uid=None, body=None):
        headers = {'Content-Type': 'application/x-www-form-urlencoded'}
        if uid is not None:
            headers['Cookie'] = self.cookie(uid)
        kwargs = {'method': method, 'headers': headers, 'follow_redirects': False}
        if body is not None:
            kwargs['body'] = urlencode(body)
        self.render.reset_mock()
        FakePusher.calls.clear()
        return self.fetch(path, **kwargs)

    def assert_allowed(self, method, path, body, uid, status, changes_data=True):
        before = self.db.snapshot()
        response = self.request(method, path, uid=uid, body=body)
        self.assertEqual(response.code, status, (path, response.body[:200]))
        changed = self.db.snapshot() != before
        self.assertEqual(changed, changes_data, f'{uid} GET/POST {path} 数据是否改写')

    def assert_denied(self, method, path, body, uid, status=401):
        before = self.db.snapshot()
        response = self.request(method, path, uid=uid, body=body)
        self.assertEqual(response.code, status, (path, response.body[:200]))
        self.assertEqual(self.db.snapshot(), before, f'{uid} {method} {path} 被拒时不应改写数据')

    def assert_anonymous(self, method, path, body=None):
        before = self.db.snapshot()
        response = self.request(method, path, body=body)
        if method == 'GET':
            self.assertEqual(response.code, 302, path)
            self.assertTrue(response.headers['Location'].startswith('/login'), path)
        else:
            self.assertEqual(response.code, 403, path)
        self.assertEqual(self.db.snapshot(), before, f'匿名 {method} {path} 不应改写数据')

    # ---- 任务：定时、分组、日志 ----
    def test_task_settime_is_owner_only(self):
        path = f'/task/{self.OWNER_TASK}/settime'
        body = {'sw': 'true', 'mode': 'ontime', 'time': '08:30:00', 'date': '2030-06-01'}
        self.assert_allowed('POST', path, body, OWNER, 200)
        task = self.db.tasks[self.OWNER_TASK]
        self.assertEqual(task['disabled'], False)
        self.assertGreater(task['next'], time.time())
        self.assertEqual(json.loads(task['newontime'])['time'], '08:30:00')

        self.db.tasks[self.OWNER_TASK]['disabled'] = True
        self.assert_denied('POST', path, body, OTHER)
        self.assert_denied('POST', path, body, ADMIN)
        self.assertTrue(self.db.tasks[self.OWNER_TASK]['disabled'])
        self.assert_anonymous('POST', path, body)

    def test_task_group_is_owner_only(self):
        base = f'/task/{self.OWNER_TASK}/group'
        self.assert_allowed('GET', base, None, OWNER, 200, changes_data=False)
        self.assert_allowed('POST', base, {'New_group': 'work'}, OWNER, 302)
        self.assertEqual(self.db.tasks[self.OWNER_TASK]['_groups'], 'work')

        self.assert_denied('GET', base, None, OTHER)
        self.assert_denied('POST', base, {'New_group': 'work'}, OTHER)
        self.assert_denied('POST', base, {'New_group': 'work'}, ADMIN)
        self.assert_anonymous('GET', base)
        self.assert_anonymous('POST', base, {'New_group': 'work'})

    def test_task_log_delete_is_owner_only(self):
        path = f'/task/{self.OWNER_TASK}/log/del'
        self.assert_denied('POST', path, {'day': '0'}, OTHER)
        self.assert_denied('POST', path, {'day': '0'}, ADMIN)
        self.assertEqual(len(self.db.tasklogs), 2)
        self.assert_anonymous('POST', path, {'day': '0'})

        self.assert_allowed('POST', path, {'day': '0'}, OWNER, 302)
        self.assertEqual(self.db.tasklogs, {})

    def test_missing_task_returns_404(self):
        self.assert_denied('POST', '/task/999/settime', {'sw': 'false'}, OWNER, status=404)

    # ---- 模板分组 ----
    def test_tpl_group_is_owner_only(self):
        base = f'/tpl/{self.OWNER_TPL}/group'
        self.assert_allowed('GET', base, None, OWNER, 200, changes_data=False)
        self.assert_allowed('POST', base, {'New_group': 'work'}, OWNER, 302)
        self.assertEqual(self.db.tpls[self.OWNER_TPL]['_groups'], 'work')

        self.assert_denied('GET', base, None, OTHER)
        self.assert_denied('POST', base, {'New_group': 'work'}, OTHER)
        self.assert_denied('POST', base, {'New_group': 'work'}, ADMIN)
        self.assert_anonymous('GET', base)
        self.assert_anonymous('POST', base, {'New_group': 'work'})

    def test_public_tpl_group_readable_but_only_admin_may_write(self):
        base = f'/tpl/{self.PUBLIC_TPL}/group'
        self.assert_allowed('GET', base, None, OTHER, 200, changes_data=False)
        self.assert_denied('POST', base, {'New_group': 'hijack'}, OTHER)
        self.assert_allowed('POST', base, {'New_group': 'official'}, ADMIN, 302)
        self.assertEqual(self.db.tpls[self.PUBLIC_TPL]['_groups'], 'official')

    # ---- 批量操作 ----
    def test_batch_delete_checks_every_task_and_rolls_back(self):
        path = f'/tasks/{OWNER}'
        body = {'taskids': json.dumps([self.SPARE_TASK]), 'func': 'Del'}
        # 批量接口把处理过程中的异常渲染成失败页，HTTP 状态仍是 200
        self.assert_denied('POST', f'/tasks/{OTHER}', body, OTHER, status=200)
        self.assert_denied('POST', path, body, ADMIN, status=200)
        self.assertIn(self.SPARE_TASK, self.db.tasks)

        response = self.request('POST', path, uid=OWNER, body=body)
        self.assertEqual(response.code, 200)
        self.assertIn('操作成功', response.body.decode())
        self.assertNotIn(self.SPARE_TASK, self.db.tasks)

        # 自己的任务与他人在前：整批回滚，自己的任务也不能被删
        mixed = {'taskids': json.dumps([self.OTHER_TASK, self.OWNER_TASK]), 'func': 'Del'}
        response = self.request('POST', path, uid=OWNER, body=mixed)
        self.assertEqual(response.code, 200)
        self.assertNotIn('操作成功', response.body.decode())
        self.assertIn(self.OWNER_TASK, self.db.tasks)
        self.assertIn(self.OTHER_TASK, self.db.tasks)
        self.assert_anonymous('POST', path, body)

    def test_batch_set_group_checks_every_task(self):
        path = f'/tasks/{OWNER}'
        body = {'taskids': json.dumps([self.OWNER_TASK]), 'func': 'setGroup', 'groupValue': 'daily'}
        self.assert_denied('POST', f'/tasks/{OTHER}', body, OTHER, status=200)
        self.assert_denied('POST', path, body, ADMIN, status=200)
        self.assertEqual(self.db.tasks[self.OWNER_TASK]['_groups'], 'None')

        response = self.request('POST', path, uid=OWNER, body=body)
        self.assertEqual(response.code, 200)
        self.assertIn('操作成功', response.body.decode())
        self.assertEqual(self.db.tasks[self.OWNER_TASK]['_groups'], 'daily')

        foreign = {'taskids': json.dumps([self.OTHER_TASK]), 'func': 'setGroup', 'groupValue': 'x'}
        response = self.request('POST', path, uid=OWNER, body=foreign)
        self.assertNotIn('操作成功', response.body.decode())
        self.assertEqual(self.db.tasks[self.OTHER_TASK]['_groups'], 'None')
        self.assert_anonymous('POST', path, body)

    def test_missing_taskids_reports_failure_without_success_banner(self):
        response = self.request('POST', f'/tasks/{OWNER}', uid=OWNER, body={'func': 'Del'})
        self.assertEqual(response.code, 200)
        self.assertNotIn('操作成功', response.body.decode())

    # ---- 批量设置页 ----
    def test_task_multi_ignores_url_userid(self):
        selected = {'selectedtasks': json.dumps({str(self.OWNER_TASK): 1})}
        # URL 里填的是别人的 id，仍以当前登录用户为准
        response = self.request('POST', f'/task/{OWNER}/multi?op=disable', uid=OTHER, body=selected)
        self.assertEqual(response.code, 200)
        self.assertIn('用户id与任务的用户id不一致', self.render.call_args.kwargs['log'])
        self.assertFalse(self.db.tasks[self.OWNER_TASK]['disabled'])

        self.assert_allowed('POST', f'/task/{OWNER}/multi?op=disable', selected, OWNER, 200)
        self.assertTrue(self.db.tasks[self.OWNER_TASK]['disabled'])
        self.assert_anonymous('POST', f'/task/{OWNER}/multi?op=disable', selected)

    def test_tasks_info_only_returns_own_tasks(self):
        path = f'/task/{OWNER}/get_tasksinfo'
        body = {str(self.OWNER_TASK): 'true'}
        for uid in (OTHER, ADMIN):
            response = self.request('POST', path, uid=uid, body=body)
            self.assertEqual(response.code, 200)
            self.assertEqual(self.render.call_args.kwargs['tasks'], [], uid)

        self.request('POST', path, uid=OWNER, body=body)
        self.assertEqual(self.render.call_args.kwargs['tasks'][0]['id'], self.OWNER_TASK)
        self.assert_anonymous('POST', path, body)

    # ---- 推送配置 ----
    PUSH_ENV = {
        'wxpusher_token': '', 'skey': '', 'barkurl': 'https://bark.example.test',
        'qywx_token': '', 'tg_token': '', 'dingding_token': '', 'qywx_webhook': '',
        'wxpusher_spt': '',
    }

    def test_push_registration_is_owner_or_admin(self):
        base = f'/user/{OWNER}/regpush'
        body = {'func': 'reg', 'env': json.dumps(self.PUSH_ENV)}
        self.assert_allowed('GET', base, None, OWNER, 200, changes_data=False)
        self.assert_allowed('POST', base, body, OWNER, 200)
        self.assertEqual(self.db.users[OWNER]['barkurl'], 'https://bark.example.test/')

        self.assert_denied('GET', base, None, OTHER)
        self.assert_denied('POST', base, body, OTHER)
        self.assertEqual(self.db.users[OWNER]['barkurl'], 'https://bark.example.test/')
        admin_env = dict(self.PUSH_ENV, barkurl='https://admin.example.test')
        self.assert_allowed('POST', base, {'func': 'reg', 'env': json.dumps(admin_env)}, ADMIN, 200)
        self.assertEqual(self.db.users[OWNER]['barkurl'], 'https://admin.example.test/')
        self.assert_anonymous('GET', base)
        self.assert_anonymous('POST', base, body)

    def test_push_switches_are_owner_or_admin(self):
        base = f'/user/{OWNER}/pushsw'
        body = {'env': json.dumps({'ErrTolerateCnt': 0, 'push_batch_sw': 'on',
                                   'push_batch_value': '', 'push_batch_delta': ''})}
        self.assert_allowed('GET', base, None, OWNER, 200, changes_data=False)
        self.assert_allowed('POST', base, body, OWNER, 200)
        self.assertEqual(json.loads(self.db.users[OWNER]['push_batch'])['sw'], True)

        self.assert_denied('GET', base, None, OTHER)
        self.assert_denied('POST', base, body, OTHER)
        self.assertEqual(json.loads(self.db.users[OWNER]['push_batch'])['sw'], True)
        self.assert_allowed('POST', base, body, ADMIN, 200, changes_data=False)
        self.assert_anonymous('GET', base)
        self.assert_anonymous('POST', base, body)

    def test_push_switches_do_not_touch_other_users_tasks(self):
        before = copy.deepcopy(self.db.tasks[self.OTHER_TASK])
        body = {'env': json.dumps({'ErrTolerateCnt': 0, 'push_batch_sw': '',
                                   'push_batch_value': '', 'push_batch_delta': ''})}
        self.assert_allowed('POST', f'/user/{OWNER}/pushsw', body, OWNER, 200)
        self.assertEqual(json.loads(self.db.tasks[self.OWNER_TASK]['pushsw'])['pushen'], False)
        self.assertEqual(self.db.tasks[self.OTHER_TASK], before)

    # ---- 自定义推送与改密页 ----
    def test_custom_pusher_is_owner_or_admin(self):
        base = f'/util/custom/{OWNER}/pusher'
        body = {'btn': 'regbtn', 'mode': 'GET', 'curl': 'https://push.example.test',
                'headers': '', 'postData': '', 'postMethod': ''}
        with mock.patch.object(user_mod, 'Pusher', FakePusher):
            self.assert_allowed('GET', base, None, OWNER, 200, changes_data=False)
            self.assert_denied('POST', base, body, OTHER)
            self.assertEqual(FakePusher.calls, [], '被拒请求不应发起推送测试')
            self.assert_allowed('POST', base, body, OWNER, 200)
            self.assertEqual(json.loads(self.db.users[OWNER]['diypusher'])['curl'],
                             'https://push.example.test')
            # 管理员提交的是同一份配置，内容不变
            self.assert_allowed('POST', base, body, ADMIN, 200, changes_data=False)
        self.assert_anonymous('GET', base)
        self.assert_anonymous('POST', base, body)

    def test_password_page_is_owner_or_admin(self):
        base = f'/user/{OWNER}/setnewpwd'
        self.assert_allowed('GET', base, None, OWNER, 200, changes_data=False)
        self.assert_denied('GET', base, None, OTHER)
        self.assert_allowed('GET', base, None, ADMIN, 200, changes_data=False)
        self.assert_anonymous('GET', base)


if __name__ == '__main__':
    unittest.main()
